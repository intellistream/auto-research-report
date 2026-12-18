"""Offline adversarial replays for the three findings in P2.8 Audit1."""

import time
from copy import deepcopy
from html import escape
from html.parser import HTMLParser

import httpx
import pytest
import test_topic_engine_p28 as p28
import test_topic_p2b_synthesis_and_budget as p2b
import test_topic_research_synthesis as fixture
from test_source_supplement_formats import pdf_bytes
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import paper_fulltext, reports
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.verification import Deadline


@pytest.mark.parametrize(
    "left,right",
    [
        ("Model 1.2", "Model 1-2"),
        ("Model 1.2.3", "Model 1-2-3"),
        ("Model1.2", "Model1-2"),
        ("Model 12.5", "Model 12 5"),
        ("Model 1-2", "Model 1 2"),
        ("Model 1.2", "Model 1–2"),
    ],
)
def test_title_numeric_separators_do_not_collide(left, right):
    assert paper_fulltext.normalize_paper_title(left) != paper_fulltext.normalize_paper_title(right)


@pytest.mark.parametrize("format", ["html", "pdf"])
@pytest.mark.parametrize(
    "expected,actual", [("Model 1.2", "Model 1-2"), ("!!!", "???"), (" ", " ")]
)
def test_title_identity_entry_rejects_numeric_collisions_and_empty_normalized_titles(
    format, expected, actual, monkeypatch
):
    stamp = "arXiv: 2610.28637v1"
    body = f"<h1>{actual}</h1>{stamp}<section><h2>Method</h2>Original evidence.</section>".encode()
    if format == "pdf":
        first = stamp + " " + actual + " Abstract."
        monkeypatch.setattr(
            arxiv,
            "bounded_pdf_pages",
            lambda *a, **k: (first, {"page=1": first}, {"metadata_title": actual}),
        )
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2610.28637",
            version="v1",
            title=expected,
            format=format,
            deadline=time.monotonic() + 20,
            title_normalizer=paper_fulltext.normalize_paper_title,
        )


@pytest.mark.parametrize("title", ["Model 1.2", "!!!", "GPU--CPU Serving"])
def test_html_without_body_heading_cannot_trust_a_forged_head_title(title):
    # The requested title/version are copied into page metadata, while the
    # article has no document title. Head metadata alone is not identity.
    body = f"<title>{escape(title)}</title>arXiv: 2610.28637v1<section><h2>Method</h2>Unrelated article.</section>".encode()
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2610.28637",
            version="v1",
            title=title,
            format="html",
            deadline=time.monotonic() + 20,
            title_normalizer=paper_fulltext.normalize_paper_title,
        )


@pytest.mark.parametrize("metadata", ["Model 1-2", "A Different Paper", "???"])
def test_pdf_matching_first_page_never_overrides_conflicting_metadata(metadata, monkeypatch):
    first = "arXiv: 2610.28637v1 Model 1.2 Abstract."
    monkeypatch.setattr(
        arxiv,
        "bounded_pdf_pages",
        lambda *a, **k: (first, {"page=1": first}, {"metadata_title": metadata}),
    )
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            b"PDF",
            arxiv_id="2610.28637",
            version="v1",
            title="Model 1.2",
            format="pdf",
            deadline=time.monotonic() + 20,
            title_normalizer=paper_fulltext.normalize_paper_title,
        )


@pytest.mark.parametrize(
    "metadata,accepted", [("Model 1.2", True), ("Model 1-2", False), ("???", False)]
)
def test_real_pdf_parser_preserves_title_numeric_identity(metadata, accepted):
    body = pdf_bytes(title="Model 1.2", metadata_title=metadata)
    arguments = {
        "arxiv_id": "2612.00001",
        "version": "v1",
        "title": "Model 1.2",
        "format": "pdf",
        "deadline": time.monotonic() + 20,
        "title_normalizer": paper_fulltext.normalize_paper_title,
    }
    if accepted:
        assert arxiv.parse_fixed_version_source(body, **arguments)[0]
    else:
        with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
            arxiv.parse_fixed_version_source(body, **arguments)


@pytest.mark.parametrize(
    "expected,actual", [("Model 1.2", "Model 1-2"), ("GPU--CPU", "gpu—cpu"), ("!!!", "???")]
)
def test_default_screening_title_comparison_stays_strict(expected, actual):
    body = (
        f"<h1>{actual}</h1>arXiv: 2610.28637v1<section><h2>Method</h2>Evidence.</section>".encode()
    )
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body,
            arxiv_id="2610.28637",
            version="v1",
            title=expected,
            format="html",
            deadline=time.monotonic() + 20,
        )


@pytest.mark.parametrize("row", p28.GOLD["titles"], ids=lambda row: row["id"])
def test_real_titles_still_allow_case_double_colons_latex_and_non_numeric_dashes(row):
    rendered = row["title"].upper().replace(":", "::\n").replace("--", "—")
    assert paper_fulltext.normalize_paper_title(
        row["title"]
    ) == paper_fulltext.normalize_paper_title(rendered)
    assert paper_fulltext.normalize_paper_title(
        "S$^2$: GPU--CPU Model 1.2"
    ) == paper_fulltext.normalize_paper_title("S²:: GPU–CPU Model 1.2")


FRAGMENTS = [
    "此外，实验表明；",
    "实验结果表明：",
    "上述两项指标在集群上。",
    "但在多节点下仍",
    "在开启前缀缓存并限制批大小后。",
    "另外，研究结果显示：",
    "该方法在多节点下仍然可以",
    "该模型将",
    "该模型会",
    "该模型需要",
    "该模型在多节点下可能",
    "作者报告；",
    "此外，作者报告：",
    "数据显示：",
]


@pytest.mark.parametrize("text", FRAGMENTS)
def test_missing_predicate_introductions_and_truncated_auxiliaries_are_fragments(text):
    assert synthesis._orphaned_sentence(text, previous="延迟下降 20%。")


@pytest.mark.parametrize("text", FRAGMENTS)
def test_fragment_removal_keeps_original_text_in_the_checklist(text):
    previous, after = "延迟下降 20%。", "验证边界仍需单独确认。"
    fragment = text if text.endswith(("。", "；", ";", "!", "?")) else text + "。"
    warning = {
        "path": "abstract",
        "claim": "已撤回的其他结果",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    retained = synthesis._retain_draft({"abstract": previous + fragment + after}, [warning])
    assert retained["abstract"] == previous + after + "待人工复核。"
    assert any(row.get("claim") == fragment for row in retained["needsReview"])


@pytest.mark.parametrize("text", FRAGMENTS)
def test_terminal_fragment_receipt_is_the_exact_original_span(text):
    previous = "延迟下降 20%。"
    warning = {
        "path": "abstract",
        "claim": "已撤回的其他结果",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": previous + text}, [warning])
    assert result["abstract"] == previous + "待人工复核。"
    assert any(row.get("claim") == text for row in result["needsReview"])


@pytest.mark.parametrize(
    "text",
    [
        "则吞吐量提高且延迟下降。",
        "并减少调度开销。",
        "却增加了内存占用。",
        "或采用备用执行路径。",
        "但在多节点下仍保持正确输出。",
        "上述两项指标在集群上均有所改善。",
        "此外，实验表明缓存命中率提高。",
        "并满足部署需要。",
        "并提供新的研究机会。",
        "或参加研究讨论会。",
        "并创造新的可能。",
    ],
)
def test_complete_predicates_and_omitted_parallel_subjects_survive_with_valid_previous(text):
    assert not synthesis._orphaned_sentence(text, previous="延迟下降 20%。")
    warning = {
        "path": "abstract",
        "claim": "另一个已撤回结果",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": "延迟下降 20%。" + text}, [warning])
    assert "延迟下降 20%。" + text in result["abstract"]


@pytest.mark.parametrize(
    "text",
    ["则吞吐量提高且延迟下降。", "并减少调度开销。", "却增加内存占用。", "或采用备用执行路径。"],
)
def test_connective_results_without_a_retained_antecedent_are_isolated(text):
    assert synthesis._orphaned_sentence(text)
    unsafe = "延迟下降 999%。"
    warning = {
        "path": "abstract",
        "claim": "延迟下降 999%",
        "context": unsafe,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    result = synthesis._retain_draft({"abstract": unsafe + text + "后续仍需验证。"}, [warning])
    assert text not in result["abstract"] and "999" not in result["abstract"]
    assert "后续仍需验证。" in result["abstract"]


@pytest.mark.parametrize(
    "text",
    [
        "若批大小固定，则缓存命中率提高。",
        "如果负载不变，则吞吐量提高且延迟下降。",
        "在多节点下，吞吐量提高且延迟下降。",
    ],
)
def test_complete_condition_and_conclusion_pairs_are_not_fragments(text):
    assert not synthesis._orphaned_sentence(text, previous="延迟下降 20%。")


@pytest.mark.parametrize(
    "premise", ["若批大小保持不变。", "如果负载固定。", "在开启前缀缓存并限制批大小后。"]
)
def test_retained_condition_can_govern_a_complete_following_consequence(premise):
    conclusion = "则吞吐量提高且延迟下降。"
    assert not synthesis._orphaned_sentence(conclusion, previous=premise)
    warning = {
        "path": "abstract",
        "claim": "已撤回的其他结果",
        "context": premise,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft({"abstract": premise + conclusion}, [warning])
    assert premise + conclusion in body["abstract"]


@pytest.mark.parametrize(
    "previous,text",
    [
        ("此外，实验表明；", "则吞吐量提高。"),
        ("上述两项指标在集群上。", "并降低延迟。"),
        ("延迟下降 20%。", "则上述两项指标。"),
        ("延迟下降 20%。", "并在集群上。"),
        ("延迟下降 20%。", "却在多节点下仍"),
        ("若吞吐量提高仍.", "则吞吐量提高。"),
    ],
)
def test_invalid_previous_or_missing_current_predicate_is_not_a_complete_parallel_result(
    previous, text
):
    assert synthesis._orphaned_sentence(text, previous=previous)


@pytest.mark.parametrize("previous", ["若延迟没有下降。", "尚无独立复现证据。"])
def test_conditional_prohibition_keeps_its_retained_premise(previous):
    assert not synthesis._orphaned_sentence("则不得宣称减少等待。", previous=previous)


@pytest.mark.parametrize("previous", ["延迟下降 20%。", "若负载固定。"])
@pytest.mark.parametrize("separator", ["\n", "\r\n", "\n\n"])
def test_formatting_between_retained_premise_and_conclusion_does_not_delete_context(
    previous, separator
):
    conclusion = "则吞吐量提高且延迟下降。"
    assert not synthesis._orphaned_sentence(conclusion, previous=previous + separator)
    warning = {
        "path": "abstract",
        "claim": "已撤回的其他结果",
        "context": "",
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft({"abstract": previous + separator + conclusion}, [warning])
    assert previous + separator + conclusion in body["abstract"]


@pytest.mark.parametrize("separator", ["\n", "\r\n"])
def test_newline_neither_resurrects_deleted_context_nor_leaves_an_empty_whitespace_field(separator):
    unsafe, conclusion = "延迟下降 999%。", "则吞吐量提高。"
    warning = {
        "path": "abstract",
        "claim": "延迟下降 999%",
        "context": unsafe,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft(
        {"abstract": "机制保持不变。" + unsafe + separator + conclusion}, [warning]
    )
    assert body["abstract"] == "机制保持不变。待人工复核。"
    blank = synthesis._retain_draft({"abstract": unsafe + separator}, [warning])
    assert "已撤回" in blank["abstract"] and blank["abstract"] != "待人工复核。"


@pytest.mark.parametrize("path", ["abstract", "sections.0.paragraphs.0", "gaps.0.observation"])
@pytest.mark.parametrize(
    "state",
    [
        "unresolved",
        "unresolved_without_literal_claim",
        "removed_path",
        "replaced_claim",
        "withdrawn_fragment",
    ],
)
def test_revision_retains_only_current_unresolved_non_numeric_semantic_warnings(path, state):
    paper, draft, plan = p2b.draft_fixture()
    draft["sections"][1]["paragraphs"].pop()
    claim = "分离机制的因果解释仍需独立审阅。"
    draft["gaps"] = [
        {
            "title": "证据边界",
            "observation": "仅限作者描述。",
            "question": "机制是否成立？",
            "validation": "待执行验证计划：固定模型。",
            "sourceIds": [paper["id"]],
        }
    ]
    synthesis._set_text(draft, path, claim)
    previous = deepcopy(draft)
    previous["needsReview"] = [
        {
            "path": path,
            "claim": claim,
            "sourceIds": [paper["id"]],
            "reasonCode": "semantic_binding_unverified",
            "reason": "causal_explanation_unreviewed",
        }
    ]
    if state == "removed_path":
        previous["needsReview"][0]["path"] = "sections.8.paragraphs.3"
    if state == "replaced_claim":
        synthesis._set_text(draft, path, "摘录只支持阶段分离的机制描述。")
    if state == "unresolved_without_literal_claim":
        previous["needsReview"][0]["claim"] = ""
    if state == "withdrawn_fragment":
        previous["needsReview"][0].update(
            reasonCode="semantic_fragment_unverified", claim="此外，实验表明；"
        )
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: fixture.response(draft)),
    ) as client:
        body = synthesis.synthesize_research(
            plan,
            [fixture.reading(paper)],
            [paper],
            [],
            {},
            client,
            Deadline(1800),
            previous=previous,
        )
    # A rewritten claim is not a new independent semantic resolution.
    unresolved = state.startswith("unresolved") or state in {
        "replaced_claim",
        "withdrawn_fragment",
        "removed_path",
    }
    assert bool(body.get("needsReview")) is unresolved
    if unresolved:
        assert body["needsReview"][0]["claim"] == previous["needsReview"][0]["claim"]
        if state == "removed_path":
            assert body["needsReview"][0]["path"] == path
            assert body["needsReview"][0]["relocationStatus"] == "matched"
        assert synthesis.validate_research_bindings(
            body, [fixture.reading(paper)], [paper], allow_local=True
        )


def test_pending_semantic_warning_cannot_be_cleared_by_numeric_validation_or_model_approval():
    paper, body, plan = p2b.draft_fixture()
    body["sections"][1]["paragraphs"].pop()
    body["needsReview"] = [
        {
            "path": "sections.0.paragraphs.0",
            "claim": body["sections"][0]["paragraphs"][0],
            "sourceIds": [paper["id"]],
            "reasonCode": "semantic_binding_unverified",
            "reason": "causal_explanation_unreviewed",
        }
    ]
    review = {
        "approved": True,
        "questionAssessments": [
            {
                "questionId": plan["questions"][0]["id"],
                "verdict": "supported",
                "reason": "所选章节有直接证据。",
                "sourceIds": [paper["id"]],
                "sectionIndexes": [0],
            }
        ],
        "requirementAssessments": [],
        "issues": [],
    }
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(lambda _: fixture.response(review)),
    ) as client:
        result = synthesis.review_research(
            plan, body, [fixture.reading(paper)], [paper], [], client, Deadline(1800)
        )
    assert not result["approved"] and result["status"] == "needs_revision"
    assert result["questionAssessments"][0]["verdict"] == "supported"
    assert body["needsReview"][0]["reasonCode"] == "semantic_binding_unverified"


@pytest.mark.parametrize(
    "source,claim",
    [
        ("On A100, throughput does not increase 20%.", "在 A100 上，吞吐提升 20%。"),
        ("On A100, throughput increases 20%.", "在 A100 上，吞吐未提升 20%。"),
        ("No evidence supports a 20% throughput increase on A100.", "在 A100 上，吞吐提升 20%。"),
        ("On A100, throughput may increase 20%.", "在 A100 上，吞吐提升 20%。"),
        (
            "The claim of a 20% throughput increase on A100 is refuted.",
            "在 A100 上，吞吐提升 20%。",
        ),
        ("On A100, throughput increases 20%.", "在 A100 上，吞吐提升 20% 的结论已被证伪。"),
    ],
)
def test_cross_language_negation_refutation_and_modality_cannot_reverse_results(source, claim):
    assert not p28.supported(claim, {"text": source, "context": source})


@pytest.mark.parametrize(
    "before,after", [("A100", "H100"), ("P95", "P99"), ("2P2D", "4P2D"), ("突发", ""), ("重尾", "")]
)
def test_kairos_scope_guards_remain_strict_after_fragment_repairs(before, after):
    assert not p28.supported(p28.FAITHFUL_KAIROS.replace(before, after), p28.GOLD["kairos"])
    assert p28.supported(p28.FAITHFUL_KAIROS, p28.GOLD["kairos"])


@pytest.mark.parametrize(
    "abstract,questions,section_count,taxonomy",
    [
        (False, False, 0, False),
        (False, True, 2, True),
        (True, False, 1, False),
        (True, True, 3, True),
    ],
)
def test_html_anchor_boundaries_are_positional_unique_and_not_model_controlled(
    abstract, questions, section_count, taxonomy
):
    report = research_report()
    report["papers"][0]["publishedAt"] = "2026-12-09T00:00:00Z"
    report["abstract"] = "正常摘要。" if abstract else ""
    report["researchQuestions"] = ["研究问题？"] if questions else []
    template = deepcopy(report["sections"][0])
    report["sections"] = [
        {**deepcopy(template), "id": 'papers" onclick="bad', "title": '<script>"A&B"</script>'}
        for _ in range(section_count)
    ]
    report["taxonomy"] = (
        [{"problem": "问题", "approach": "方法", "tradeoff": "边界", "sourceIds": []}]
        if taxonomy
        else []
    )

    class Anchors(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids, self.links = [], []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if "id" in attrs:
                self.ids.append(attrs["id"])
            if tag == "a" and attrs.get("href", "").startswith("#"):
                self.links.append(attrs["href"][1:])

    html = reports.html_report(report)
    parsed = Anchors()
    parsed.feed(html)
    expected = {
        "pull-requests",
        "papers",
        "gaps",
        *(f"section-{i}" for i in range(1, section_count + 1)),
    }
    if abstract:
        expected.add("abstract")
    if questions:
        expected.add("research-questions")
    if taxonomy:
        expected.add("taxonomy")
    assert expected <= set(parsed.ids) and expected <= set(parsed.links)
    assert set(parsed.links) <= set(parsed.ids)
    assert set(parsed.ids) - expected <= {"references", "source-paper-prefill-decode"}
    assert len(parsed.ids) == len(set(parsed.ids))
    assert "<script>" not in html and "onclick=" not in html
