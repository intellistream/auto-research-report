"""Full-document adversarial regressions for the independent P2.6 H1 audit."""

import json
from copy import deepcopy

import httpx
import pytest
import test_topic_research_synthesis as fixture
from pypdf import PdfReader
from test_topic_engine_p26 import SOURCE
from test_topic_research_quality import research_report

from sage_vllm_daily.agents.harness import Budget, HarnessError, LLMClient, run_structured
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import evidence_reading as reader
from sage_vllm_daily.topics import query, query_plan, reports
from sage_vllm_daily.topics import research_synthesis as synthesis
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.verification import CitationError


def document():
    prefix = "背景。" * 3037
    paper = {"id": fixture.PAPER_ID, "fullText": prefix + SOURCE}
    reading = {
        "sourceId": paper["id"],
        "readDepth": "full_text_sections",
        "relevance": "direct",
        "readStatus": "read",
        "limitations": ["仅核验选中原文。"],
        "excerpts": [
            {
                "field": "fullText",
                "start": len(prefix),
                "end": len(paper["fullText"]),
                "text": SOURCE,
            }
        ],
    }
    draft = fixture.body(query_plan.build_query_plan("speculative decoding").model_dump())
    draft["abstract"] = "相对 EAGLE-3 基线提升 12–56%。"
    for section in draft["sections"]:
        section["sourceIds"] = [paper["id"]]
    draft["sections"][0]["paragraphs"] = [draft["abstract"], "原文偏移 9111–9241，可回查作者说明。"]
    draft["gaps"] = [
        {
            "title": "验证线索",
            "observation": "比较范围仅限所选原文。",
            "question": "不同输入下是否仍有差异？",
            "validation": "待执行验证计划：固定模型并对照输入。",
            "sourceIds": [paper["id"]],
        }
    ]
    assert synthesis.validate_research_bindings(draft, [reading], [paper])
    return draft, [reading], [paper]


def set_claim(draft, path, text):
    synthesis._set_text(draft, path, text)


@pytest.mark.parametrize(
    "path", ["abstract", "sections.0.paragraphs.0", "sections.2.paragraphs.0", "gaps.0.validation"]
)
@pytest.mark.parametrize(
    "text",
    [
        "Throughput is 999 tokens/s.",
        "Validation plan: throughput is 999 tokens/s.",
        "Validation plan: on 8xH100 batch 64, throughput is 999 tokens/s.",
        "Validation plan: on 8xH100 batch 64, throughput reaches 999 tokens/s.",
        "Validation plan: on 8xH100 batch 64, throughput achieves 999 tokens/s.",
        "Validation plan: on 8xH100 batch 64, throughput delivers 999 tokens/s.",
        "Validation plan: batch size 64; latency is 12 ms.",
        "Validation plan: batch size 64. Speedup is 99%.",
        "Validation plan: batch size 64, speedup is 99x.",
        "待执行验证计划：batch 64 下吞吐为 999 tokens/s。",
        "待执行验证计划：batch size 64 下实测吞吐 999 tokens/s。",
        "待执行验证计划：batch size 64，延迟为 12 ms。",
        "待执行验证计划：batch size 64，吞吐达 500 tok/s。",
        "待执行验证计划：batch size 64，吞吐达到 500 tok/s。",
        "待执行验证计划：batch size 64，吞吐提升 99%。",
        "待执行验证计划：batch size 64，延迟降低 99%。",
        "待执行验证计划：batch size 64，检验吞吐能否提升 99%。",
    ],
)
def test_plan_labels_never_hide_unbound_document_results(path, text):
    draft, readings, papers = document()
    set_claim(draft, path, text)
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, readings, papers)


@pytest.mark.parametrize(
    "path", ["abstract", "sections.0.title", "gaps.0.observation", "gaps.0.question"]
)
@pytest.mark.parametrize(
    "text", ["Validation plan: batch size 64.", "待执行验证计划：固定并发为 32，记录时延。"]
)
def test_non_plan_fields_never_exempt_experimental_parameters(path, text):
    draft, readings, papers = document()
    set_claim(draft, path, text)
    with pytest.raises(CitationError):
        synthesis.validate_research_bindings(draft, readings, papers)


@pytest.mark.parametrize(
    "path", ["sections.0.paragraphs.0", "sections.2.paragraphs.0", "gaps.0.validation"]
)
@pytest.mark.parametrize(
    "text",
    [
        "待执行验证计划：在 8xH100 上以 batch size 16/64/128、上下文 8k 对比 EAGLE-3 与 MTP 的单步验证延迟。",
        "Validation plan: on 8 x H100 with batch size 16/64/128 and context length 8k, compare EAGLE-3 and MTP latency.",
        "待执行验证计划：固定并发为 32，记录时延。",
        "拟在并发 64 下验证是否减少等待。",
    ],
)
def test_only_real_future_input_matrices_are_exempt(path, text):
    draft, readings, papers = document()
    set_claim(draft, path, text)
    assert synthesis.validate_research_bindings(draft, readings, papers)


def test_mixed_plan_is_checked_by_clause_and_retains_valid_configuration():
    draft, readings, papers = document()
    path = "sections.2.paragraphs.0"
    configuration = "Validation plan: on 8xH100 batch 64"
    set_claim(draft, path, configuration + ", throughput is 999 tokens/s.")
    body, warnings = synthesis._research_bindings(draft, readings, papers)
    assert len(warnings) == 1 and warnings[0]["claim"] == "throughput is 999 tokens/s"
    retained = synthesis._retain_draft(body, warnings)
    assert configuration in synthesis._get_text(retained, path)
    assert "999" not in synthesis._get_text(retained, path)
    assert synthesis.validate_research_bindings(retained, readings, papers)


def test_preserve_completed_cannot_save_a_response_containing_a_secret(tmp_path):
    secret = "offline-private-key-do-not-persist-fix2"
    output = tmp_path / "readings.json"
    draft, readings, papers = document()
    reading = deepcopy(readings[0])
    reading["limitations"] = [secret]
    data = fixture.response(reading).json()
    data["usage"]["total_tokens"] = 64001
    with LLMClient(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        api_key=secret,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)),
    ) as client:
        budget = Budget("topic-evidence-reading", max_tokens=64000, preserve_completed=True)
        with pytest.raises(HarnessError, match="credential"):
            result = run_structured(
                "research",
                "offline",
                "offline",
                reader.EvidenceReading,
                budget,
                client=client,
                max_retries=0,
            )
            validated = reader.validate_excerpt_bindings([result], papers)
            output.write_text(json.dumps(validated), encoding="utf-8")
        assert budget.tokens == 64001
        assert client.trace.records[0]["status"] != "validated"
        assert secret not in json.dumps(client.trace.records)
    assert not output.exists()


@pytest.mark.parametrize(
    "title,abstract",
    [
        (
            "Robot motion control",
            "Robot VLA control uses vLLM, KV cache and CUDA graph as baselines.",
        ),
        (
            "Mobile GUI Control",
            "Touchscreen action policies compare with vLLM, KV cache and CUDA graph baselines.",
        ),
        (
            "Robot motion control against vLLM KV cache CUDA graph baselines",
            "Humanoid motion diffusion and robot control.",
        ),
        (
            "Mobile GUI Control with vLLM KV cache CUDA graph baselines",
            "GUI control and touchscreen action policies.",
        ),
    ],
)
def test_robot_and_gui_baseline_keywords_never_change_the_research_subject(title, abstract):
    row = {"title": title, "abstract": abstract, "categories": ["cs.AI"]}
    assert query._paper_relevance(row, query_plan.build_query_plan("vLLM Ascend ACL Graph")) == 0


def test_pr_image_event_handler_is_escaped_by_both_real_renderers(tmp_path, monkeypatch):
    import reportlab.platypus

    report = research_report()
    report["queryPlan"]["questions"][0]["text"] = report["researchQuestions"][0]
    report["papers"][0]["publishedAt"] = "2026-11-21T00:00:00Z"
    payload = "<img src=x onerror=alert(1)>"
    text = "作者说明摘录（未独立核验）\n### Method\n**Buffers**\n" + payload
    pr = {
        "id": "pr-vllm-1",
        "repository": "vllm-project/vllm",
        "number": 1,
        "title": "Safe method",
        "url": "https://github.com/vllm-project/vllm/pull/1",
        "summary": text,
        "state": "open",
        "event": "updated",
        "eventAt": "2026-12-08T00:00:00Z",
        "updatedAt": "2026-12-08T00:00:00Z",
    }
    report["pullRequests"] = [pr]
    report["prProgress"] = [{"sourceId": pr["id"], "status": "reviewed", "optimization": text}]
    report.pop("prCoverage")
    html = reports.html_report(report)
    assert payload not in html and "&lt;img src=x onerror=alert(1)&gt;" in html
    paragraphs = []
    original = reportlab.platypus.Paragraph

    def checked_paragraph(text, *args, **kwargs):
        paragraphs.append(text)
        assert "<img" not in text
        return original(text, *args, **kwargs)

    monkeypatch.setattr(reportlab.platypus, "Paragraph", checked_paragraph)
    pdf = render_pdf(report, tmp_path / "report.pdf")
    assert any("&lt;img src=x onerror=alert(1)&gt;" in text for text in paragraphs)
    assert "onerror=alert(1)" in "\n".join(page.extract_text() for page in PdfReader(pdf).pages)
