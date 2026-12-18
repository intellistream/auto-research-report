"""Offline Audit2 counterexamples, plus complete-prose and strict-schema controls."""

import io
import json
import time
from copy import deepcopy

import httpx
import pytest
import test_topic_engine_p28_fix6 as fix6
import test_topic_p2b_synthesis_and_budget as p2b
import test_topic_research_synthesis as fixture
from pydantic import ValidationError
from test_source_supplement_formats import pdf_bytes

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient, run_structured
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.lookup import arxiv
from sage_vllm_daily.topics import paper_fulltext
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.verification import Deadline

PREVIOUS = "延迟下降 20%。"
FRAGMENTS = [
    "基于上述实验设置。",
    "关于长上下文场景。",
    "对于多节点部署而言。",
    "针对混合流量场景。",
    "就多节点部署而言。",
    "在缓存一致性方面。",
    "此外，基于上述实验设置。",
    "基于提高吞吐量的实验设置。",
    "此外，",
    "因此，",
    "同时，",
    "然而，",
    "但是，",
    "其中，",
    "Under the tested workload",
    "The experiments show that",
    "However, the system still",
    "With the tested configuration.",
    "The system under the tested workload.",
    "Based on the experimental setup.",
    "However, under the tested workload.",
    "However, the system under the tested workload.",
    "Under the workload where caching is enabled.",
    "作者指出“",
    "实验发现（",
    'The author states "',
    "作者指出‘",
    "The author states '",
    'The author states "the system remains stable',
    "作者指出“该方法在长上下文下",
    *[
        "The system " + ending
        for ending in (
            "that which where when while because if although to of in on for with by from as "
            "and or but still can may will would should could"
        ).split()
    ],
]
COMPLETE = [
    "则吞吐量提高且延迟下降。",
    "此外，吞吐量提高 20%。",
    "同时，延迟下降 20%。",
    "因此，吞吐量保持不变。",
    "相比之下，缓存占用减少。",
    "并且支持动态批处理。",
    "在缓存开启时，吞吐量提高。",
    "若缓存开启，则延迟下降。",
    "The throughput increases by 20%.",
    "However, latency remains unchanged.",
    "降低内存占用并保留精度。",
    "该方法避免重复计算。",
    "基于缓存优化提高吞吐量。",
    "基于上述实验设置，吞吐量提升 18%。",
    "关于长上下文场景，该方法将显存开销降低 30%。",
    "对于多节点部署而言，通信开销仍是主要瓶颈。",
    "针对长上下文，该方法支持动态批处理。",
    "就多节点部署而言，通信开销保持不变。",
    "在缓存一致性方面，该机制避免重复计算。",
    "Under the tested workload, P99 latency drops by 18%.",
    "The experiments show that prefix caching improves throughput.",
    "However, the system still scales linearly to 8 GPUs.",
    "作者指出“该方法在长上下文下更稳定”。",
    'The author states "prefix caching improves throughput".',
    "The author states 'prefix caching improves throughput'.",
    "The system's throughput improves.",
    "作者指出“缓存占用降低。精度保持不变”。",
]


def retained(text):
    warning = {
        "path": "abstract",
        "claim": "另一个已撤回结果",
        "context": "另一个已撤回结果",
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    return synthesis._retain_draft({"abstract": PREVIOUS + text}, [warning])


@pytest.mark.parametrize("text", FRAGMENTS)
def test_audit2_controls_follow_the_non_destructive_boundary_contract(text):
    ambiguous = text in fix6.AMBIGUOUS
    assert synthesis._clause_state(text, previous=PREVIOUS) == (
        "ambiguous" if ambiguous else "fragment"
    )
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is not ambiguous


@pytest.mark.parametrize("text", FRAGMENTS)
def test_audit2_controls_keep_the_exact_original_receipt_with_the_current_routing(text):
    result = retained(text)
    ambiguous = text in fix6.AMBIGUOUS
    assert result["abstract"] == PREVIOUS + (text if ambiguous else "") + "待人工复核。"
    assert any(
        row.get("claim") == text
        and row["reasonCode"] == "semantic_fragment_unverified"
        and row["diagnosticCode"]
        == ("ambiguous_clause_needs_review" if ambiguous else "dangling_clause_isolated")
        for row in result["needsReview"]
    )


@pytest.mark.parametrize("text", COMPLETE)
def test_complete_conclusions_and_quoted_prose_are_not_fragments(text):
    assert not synthesis._orphaned_sentence(text, previous=PREVIOUS)


@pytest.mark.parametrize("text", COMPLETE)
def test_complete_conclusions_and_quoted_prose_survive_retention_unchanged(text):
    assert PREVIOUS + text in retained(text)["abstract"]


def semantic_warning(path="abstract"):
    return {
        "path": path,
        "field": path,
        "section": "abstract" if path == "abstract" else "mechanism",
        "claim": "因果关系尚未验证。",
        "sourceIds": ["paper-p2b"],
        "sourceId": "paper-p2b",
        "matchedSourceId": "paper-p2b",
        "reasonCode": "semantic_binding_unverified",
        "reason": "causal_explanation_unreviewed",
    }


@pytest.mark.parametrize("path", ["abstract", "sections.0.paragraphs.0", "gaps.0.observation"])
@pytest.mark.parametrize("claim", ["因果关系尚未验证。", ""])
@pytest.mark.parametrize(
    "reason_code", ["semantic_binding_unverified", "semantic_fragment_unverified"]
)
def test_semantic_concerns_survive_paraphrase_with_stable_identifiers(path, claim, reason_code):
    _, previous, _ = p2b.draft_fixture()
    previous["gaps"] = [{"observation": "因果关系尚未验证。", "sourceIds": ["paper-p2b"]}]
    synthesis._set_text(previous, path, "因果关系尚未验证。")
    warning = {**semantic_warning(path), "claim": claim, "reasonCode": reason_code}
    previous["needsReview"] = [warning]
    current = deepcopy(previous)
    current.pop("needsReview")
    synthesis._set_text(current, path, "该方法的因果解释仍缺乏验证。")
    # New prose references a different source, but the concern's identity and
    # evidence receipt must survive rather than being rebound to that source.
    current["abstractSourceIds"] = ["other"]
    current["sections"][0]["sourceIds"] = ["other"]
    current["gaps"][0]["sourceIds"] = ["other"]
    result = synthesis._retain_unresolved_semantic_warnings(current, previous)
    assert len(result["needsReview"]) == 1
    carried = result["needsReview"][0]
    assert all(
        carried[key] == value
        for key, value in warning.items()
        if key not in {"path", "field", "section"}
    )
    present = claim in synthesis._get_text(result, carried["path"])
    assert carried["relocationStatus"] == ("matched" if not claim or present else "field")
    assert synthesis._retain_unresolved_semantic_warnings(result, previous) == result
    assert previous["needsReview"] == [warning]


@pytest.mark.parametrize(
    "text", ["因果关系尚未验证。", "该方法的因果解释仍缺乏验证。", "改写后的机制描述。"]
)
def test_revised_draft_cannot_close_semantic_concern_without_independent_resolution(text):
    paper, draft, plan = p2b.draft_fixture()
    draft["sections"][1]["paragraphs"].pop()
    previous = deepcopy(draft)
    previous["abstract"] = "因果关系尚未验证。"
    previous["needsReview"] = [semantic_warning()]
    draft["abstract"] = text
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
            review={"approved": True},
        )
    assert body["abstract"] == text
    warning = body["needsReview"][0]
    assert all(warning[key] == value for key, value in semantic_warning().items())
    assert warning["relocationStatus"] == ("matched" if text == previous["abstract"] else "field")
    assert synthesis.validate_research_bindings(
        body, [fixture.reading(paper)], [paper], allow_local=True
    )


@pytest.mark.parametrize("state", ["removed", "empty", "whitespace"])
def test_semantic_concern_is_cleared_only_when_target_is_gone_or_empty(state):
    previous = {"abstract": "因果关系尚未验证。", "needsReview": [semantic_warning()]}
    current = {} if state == "removed" else {"abstract": "" if state == "empty" else "  \n"}
    assert not synthesis._retain_unresolved_semantic_warnings(current, previous).get("needsReview")


def test_reverified_numeric_warning_does_not_accumulate_as_an_unresolved_semantic_concern():
    paper, draft, plan = p2b.draft_fixture()
    draft["sections"][1]["paragraphs"].pop()
    previous = deepcopy(draft)
    previous["needsReview"] = [{**semantic_warning(), "reasonCode": "numeric_binding_unverified"}]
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
    assert not body.get("needsReview")


def review_payload():
    return {
        "approved": True,
        "questionAssessments": [
            {
                "questionId": f"q{i}",
                "verdict": "supported",
                "reason": "已绑定正文。",
                "sourceIds": ["paper-p2b"],
                "sectionIndexes": [0],
            }
            for i in range(1, 5)
        ],
        "requirementAssessments": [],
        "issues": [],
    }


def damage_review(payload, index, fault):
    row = payload["questionAssessments"][index]
    if fault == "section_type":
        row["sectionIndexes"] = "raw-malformed-value-must-not-leak"
    elif fault == "missing_field":
        row.pop("reason")
    elif fault == "non_object":
        payload["questionAssessments"][index] = None
    elif fault == "extra_field":
        row["raw-secret-field-must-not-leak"] = "secret"
    elif fault == "source_type":
        row["sourceIds"] = {"paper-p2b": True}
    else:
        raise AssertionError(fault)


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize(
    "fault", ["section_type", "missing_field", "non_object", "extra_field", "source_type"]
)
@pytest.mark.parametrize("json_mode", [False, True])
def test_review_schema_isolates_one_malformed_item_without_mutating_the_input(
    index, fault, json_mode
):
    payload = review_payload()
    damage_review(payload, index, fault)
    original = deepcopy(payload)
    model = synthesis.ResearchReview
    result = (
        model.model_validate_json(json.dumps(payload))
        if json_mode
        else model.model_validate(payload)
    ).model_dump()
    assert payload == original
    assert result["questionAssessments"] == [
        row for i, row in enumerate(review_payload()["questionAssessments"]) if i != index
    ]
    assert not result["approved"]
    serialized = json.dumps(result, ensure_ascii=False)
    assert f"questionAssessments.{index}" in serialized
    assert "raw-malformed-value" not in serialized and "raw-secret-field" not in serialized
    assert result["issues"]


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("full_review", [False, True])
@pytest.mark.parametrize(
    "fault", ["section_type", "missing_field", "non_object", "extra_field", "source_type"]
)
def test_structured_callback_keeps_valid_assessments_and_returns_explicit_missing_receipt(
    index, full_review, fault
):
    paper, body, plan = p2b.draft_fixture()
    body["sections"][1]["paragraphs"].pop()
    plan["questions"] = [{"id": f"q{i}", "text": f"问题{i}是什么？"} for i in range(1, 5)]
    body["researchQuestions"] = [row["text"] for row in plan["questions"]]
    payload = review_payload()
    damage_review(payload, index, fault)
    calls = []

    def respond(request):
        calls.append(request)
        return fixture.response(payload)

    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key="fixture",
        transport=httpx.MockTransport(respond),
    ) as client:
        if full_review:
            result = synthesis.review_research(
                plan, body, [fixture.reading(paper)], [paper], [], client, Deadline(1800)
            )
        else:
            result = run_structured(
                "review",
                "offline review",
                "local data",
                synthesis.ResearchReview,
                Budget("offline", max_seconds=30, max_tokens=10000),
                client=client,
                max_retries=0,
            ).model_dump()
    assert len(calls) == 1
    assert not result["approved"]
    assert sum(row["verdict"] == "supported" for row in result["questionAssessments"]) == 3
    if full_review:
        assert len(result["questionAssessments"]) == 4
        missing = next(
            row for row in result["questionAssessments"] if row["questionId"] == f"q{index + 1}"
        )
        assert missing["verdict"] == "needs_evidence"
        assert result["status"] == "needs_revision" and result["bindingErrors"]


@pytest.mark.parametrize(
    "damage",
    [
        "array",
        "missing_questions",
        "question_string",
        "question_dict",
        "question_null",
        "too_many",
        "bad_approval",
        "bad_issues",
        "bad_requirements",
    ],
)
def test_review_top_level_contract_remains_strict(damage):
    payload = review_payload()
    if damage == "array":
        payload = []
    elif damage == "missing_questions":
        payload.pop("questionAssessments")
    elif damage.startswith("question_"):
        payload["questionAssessments"] = {
            "question_string": "bad",
            "question_dict": {},
            "question_null": None,
        }[damage]
    elif damage == "too_many":
        payload["questionAssessments"].append(deepcopy(payload["questionAssessments"][0]))
    else:
        damage_review(payload, 0, "section_type")
        payload[
            {
                "bad_approval": "approved",
                "bad_issues": "issues",
                "bad_requirements": "requirementAssessments",
            }[damage]
        ] = "bad"
    with pytest.raises(ValidationError):
        synthesis.ResearchReview.model_validate(payload)


def test_multiple_malformed_questions_are_isolated_and_valid_review_remains_unchanged():
    payload = review_payload()
    assert synthesis.ResearchReview.model_validate(payload).model_dump() == payload
    damage_review(payload, 0, "non_object")
    damage_review(payload, 2, "missing_field")
    result = synthesis.ResearchReview.model_validate(payload).model_dump()
    assert [row["questionId"] for row in result["questionAssessments"]] == ["q2", "q4"]
    assert not result["approved"]
    assert "questionAssessments.0" in result["issues"][0]["claim"]
    assert "questionAssessments.2.reason" in result["issues"][0]["claim"]


def test_non_json_model_response_still_fails_the_structured_contract():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "not JSON"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    with (
        LLMClient(
            ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
            api_key="fixture",
            transport=httpx.MockTransport(respond),
        ) as client,
        pytest.raises(HarnessError, match="JSON"),
    ):
        run_structured(
            "review",
            "offline",
            "local data",
            synthesis.ResearchReview,
            Budget("offline", max_seconds=30, max_tokens=10000),
            client=client,
            max_retries=0,
        )
    assert len(calls) == 1


SOURCE = (
    "On 8x A100 with 4096 context and prefill-decode disaggregation, KV cache memory drops by 30%."
)
TRANSLATION = "在 8 张 A100、4096 上下文和 PD 分离条件下，KV 缓存显存降低 30%。"


@pytest.mark.parametrize(
    "source,claim",
    [
        (SOURCE, TRANSLATION),
        (SOURCE.replace(", KV", " KV"), TRANSLATION),
        ("On 8x A100 throughput increases by 20%.", "在 8 张 A100 上，吞吐量提高 20%。"),
        (
            "With 4096 context KV cache memory drops by 30%.",
            "在 4096 上下文下，KV 缓存显存降低 30%。",
        ),
        ("On 8x A100, throughput increases by 20%.", "在 8 张 A100 上，吞吐量提高 20%。"),
        (
            "With 4096 context, KV cache memory drops by 30%.",
            "在 4096 上下文下，KV 缓存显存降低 30%。",
        ),
        (
            "With prefill-decode disaggregation, KV cache memory drops by 30%.",
            "在 PD 分离条件下，KV 缓存显存降低 30%。",
        ),
    ],
)
def test_cross_language_hardware_counts_context_and_pd_memory_are_faithful(source, claim):
    excerpt = {"text": source, "context": source}
    assert all(
        synthesis._supported_claim(part, context, excerpt)
        for part, context in synthesis._claims(claim)
    )


@pytest.mark.parametrize(
    "claim",
    [
        TRANSLATION.replace("8 张", "4 张"),
        TRANSLATION.replace("8 张 ", ""),
        TRANSLATION.replace("A100", "H100"),
        TRANSLATION.replace("4096", "8192"),
        TRANSLATION.replace("4096 上下文和 ", ""),
        TRANSLATION.replace("PD 分离", "TP 并行"),
        TRANSLATION.replace("和 PD 分离条件", ""),
        TRANSLATION.replace("KV 缓存显存", "权重显存"),
        TRANSLATION.replace("降低", "提高"),
        TRANSLATION.replace("30%", "31%"),
    ],
)
def test_cross_language_translation_never_invents_or_drops_a_measured_premise(claim):
    assert not synthesis._supported_claim(claim, claim, {"text": SOURCE, "context": SOURCE})


def parse_pdf(body, expected):
    return arxiv.parse_fixed_version_source(
        body,
        arxiv_id="2612.00001",
        version="v1",
        title=expected,
        format="pdf",
        deadline=time.monotonic() + 20,
        title_normalizer=paper_fulltext.normalize_paper_title,
    )


@pytest.mark.parametrize(
    "claim", [TRANSLATION, TRANSLATION.replace("8 张", "4 张"), TRANSLATION.replace("30%", "90%")]
)
def test_cross_language_result_goes_through_the_actual_reading_binding_gate(claim):
    paper = {"id": "paper-p2b", "summary": SOURCE}
    draft = {
        "abstract": claim,
        "abstractSourceIds": [paper["id"]],
        "researchQuestions": ["测得的边界是什么？"],
        "sections": [{"title": "实测条件", "paragraphs": [claim], "sourceIds": [paper["id"]]}],
        "taxonomy": [],
        "gaps": [],
    }
    _, warnings = synthesis._research_bindings(
        draft, [fixture.reading(paper)], [paper], allow_local=True
    )
    assert bool(warnings) is (claim != TRANSLATION)


@pytest.mark.parametrize("extra", ["，能耗为 900 W", "，压缩指标为 900", "，带宽为 900 GB/s"])
def test_recognized_configuration_never_exempts_an_extra_unverified_number(extra):
    claim = "在 8 张 A100、4096 上下文和 PD 分离条件下" + extra + "。"
    assert not synthesis._supported_claim(claim, claim, {"text": SOURCE, "context": SOURCE})


@pytest.mark.parametrize(
    "actual",
    [
        "Efficient LLM Inference with Unrelated Scheduling",
        "Efficient LLM Inference: A Different Paper",
        "Efficient LLM Inference\nfor Graph Search",
    ],
)
@pytest.mark.parametrize("metadata", [{}, {"metadata_title": ""}])
def test_pdf_without_metadata_cannot_bind_a_shared_short_title_prefix(
    actual, metadata, monkeypatch
):
    first = "arXiv: 2612.00001v1 " + actual + " Abstract: original body."
    monkeypatch.setattr(
        arxiv, "bounded_pdf_pages", lambda *a, **k: (first, {"page=1": first}, metadata)
    )
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        parse_pdf(b"PDF", "Efficient LLM Inference")


@pytest.mark.parametrize(
    "title",
    [
        "Efficient LLM Inference",
        "Efficient LLM Inference: Cache-Aware Serving",
        "Abstract Interpretation for Efficient LLM Inference",
    ],
)
def test_real_pdf_without_metadata_requires_the_whole_title(title):
    assert parse_pdf(pdf_bytes(title=title, metadata_title=""), title)[0]
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        parse_pdf(pdf_bytes(title=title + ": Another Study", metadata_title=""), title)


def test_real_pdf_without_metadata_allows_title_wrapping_and_an_explicit_abstract_boundary():
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    output = io.BytesIO()
    document = canvas.Canvas(output, invariant=1)
    document.setTitle("")
    for y, text in [
        (760, "Efficient LLM Inference:"),
        (740, "Cache-Aware Serving"),
        (710, "Abstract: This study evaluates an offline fixture."),
        (680, "arXiv: 2612.00001v1"),
    ]:
        document.drawString(50, y, text)
    document.save()
    assert parse_pdf(output.getvalue(), "Efficient LLM Inference: Cache-Aware Serving")[0]
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        parse_pdf(output.getvalue(), "Efficient LLM Inference")


def test_default_pdf_normalizer_preserves_legacy_prefix_policy_while_topic_rejects_it():
    body = pdf_bytes(title="Efficient LLM Inference: A Different Study", metadata_title="")
    arguments = dict(
        arxiv_id="2612.00001",
        version="v1",
        title="Efficient LLM Inference",
        format="pdf",
        deadline=time.monotonic() + 20,
    )
    assert arxiv.parse_fixed_version_source(body, **arguments)[0]
    with pytest.raises(arxiv.ArxivSourceIntegrityError, match="title_mismatch"):
        arxiv.parse_fixed_version_source(
            body, **arguments, title_normalizer=paper_fulltext.normalize_paper_title
        )
