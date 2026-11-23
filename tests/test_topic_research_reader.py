"""Research synthesis remains visible, cited, and consistent across HTML and PDF."""

import pytest
from test_topic_verification import with_verification, workflow_report

from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.reports import html_report, reader_analysis


def research_report():
    report = with_verification(workflow_report())
    report["researchSynthesis"] = {"status": "approved"}
    report["sections"][0].update(
        title="先读什么、如何借鉴",
        paragraphs=["先读论文的缓存迁移条件，再核查 PR 的元数据恢复路径。"],
        sourceIds=["paper-one", "pr-one"],
    )
    report["taxonomy"] = [
        {
            "problem": "迁移成本与复用收益",
            "approach": "将迁移路径与状态恢复路径分别测量。",
            "tradeoff": "跨设备结论需固定硬件和请求分布后验证。",
            "sourceIds": ["paper-one", "pr-one"],
        }
    ]
    return report


def test_html_shows_research_synthesis_before_detailed_evidence_with_real_links():
    report = research_report()
    report["sections"][0]["paragraphs"].append("<script>不执行的来源文本</script>")
    document = html_report(report)
    start = document.index('<section id="research-analysis">')
    end = document.index('<section id="pull-requests">')
    analysis = document[start:end]
    assert "研究综合" in analysis
    assert report["abstract"] in analysis
    assert report["researchQuestions"][0] in analysis
    assert "先读什么、如何借鉴" in analysis
    assert "机制比较" in analysis
    assert "代价与适用条件" in analysis
    assert report["taxonomy"][0]["tradeoff"] in analysis
    assert 'href="https://arxiv.org/abs/2611.00001"' in analysis
    assert 'href="https://github.com/vllm-project/vllm/pull/100"' in analysis
    assert "<script>" not in analysis and "&lt;script&gt;" in analysis
    assert "<dt>问题</dt>" in document[end:]
    assert "Research Gap" in document[end:]


def test_reader_drops_unknown_bindings_and_omits_empty_sections():
    report = research_report()
    report.update(abstract="", researchQuestions=[])
    report["sections"][0]["sourceIds"] = ["missing-source"]
    report["taxonomy"][0]["sourceIds"] = ["paper-one", "missing-source"]
    assert reader_analysis(report) is None
    document = html_report(report)
    assert 'id="research-analysis"' not in document
    assert 'id="mechanism-comparison"' not in document
    assert "missing-source" not in document


def test_independent_synthesis_status_is_separate_from_unfinished_pr_review():
    report = research_report()
    report["review"]["status"] = "needs_review"
    assert reader_analysis(report)["notice"] == ""
    assert "综合结论待核查" not in html_report(report)
    assert "部分材料待核查" in html_report(report)
    report["researchSynthesis"]["status"] = "needs_review"
    assert "尚待核查" in reader_analysis(report)["notice"]
    assert "尚待核查" in html_report(report)
    report.pop("researchSynthesis")
    assert "尚待核查" in reader_analysis(report)["notice"]


def test_unavailable_legacy_abstract_is_not_presented_as_research_synthesis():
    report = research_report()
    report.pop("researchSynthesis")
    report.update(synthesisStatus="unavailable", sections=[], taxonomy=[])
    report["review"]["status"] = "unavailable"
    assert reader_analysis(report) is None


def test_pdf_contains_same_research_prose_and_external_source_links(tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    from pathlib import Path

    from reportlab.platypus import SimpleDocTemplate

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
        pytest.skip("A CJK TrueType font is required")
    paragraphs = []

    def capture_build(self, story, **kwargs):
        paragraphs.extend(getattr(item, "text", "") for item in story)

    monkeypatch.setattr(SimpleDocTemplate, "build", capture_build)
    report = research_report()
    render_pdf(report, tmp_path / "research.pdf", font_path=font)
    content = "\n".join(paragraphs)
    assert content.index("研究综合") < content.index("PR 进展")
    assert report["abstract"] in content
    assert report["sections"][0]["paragraphs"][0] in content
    assert report["taxonomy"][0]["tradeoff"] in content
    assert '<link href="https://arxiv.org/abs/2611.00001"' in content
    assert '<link href="https://github.com/vllm-project/vllm/pull/100"' in content
