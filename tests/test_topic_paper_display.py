"""Paper exports distinguish publication periods, access and approved reading."""

from copy import deepcopy
from pathlib import Path

import pytest
from test_topic_verification import with_verification, workflow_report

from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.reports import (
    html_report,
    query_evidence_groups,
    reader_sources,
)


def paper_report():
    report = with_verification(workflow_report())
    paper = report["papers"][0]
    paper.update(
        period="recent",
        authors=["First Author", {"name": "Second Author"}],
        evidenceLevel="论文全文文本",
        fullText={
            "status": "available",
            "format": "html",
            "url": "https://arxiv.org/html/2611.00001v1",
            "blocks": [{"id": "p3-method", "page": 3, "section": "4. Evaluation"}],
            "visualLimitations": ["图 2 尚未视觉核对。"],
        },
        readingCard={
            "status": "approved",
            "accessLevel": "full_text_read",
            "problem": "跨设备缓存迁移成本是否抵消复用收益？",
            "method": "固定请求分布比较迁移开关。",
            "findings": [
                {
                    "claim": "作者仅在固定请求分布下观察到收益。",
                    "blockId": "p3-method",
                    "quote": "The gain is limited to the measured request distribution.",
                }
            ],
            "conditions": ["相同设备", "固定请求分布"],
            "limitations": "尚无跨设备测量。",
            "transfer": "将迁移成本与状态恢复分开测量。",
            "readingGuide": ["先读方法第 3 节", "再读评估第 4 节"],
        },
    )
    background = {
        "id": "classic-cache",
        "period": "background",
        "title": "Classic Cache Design",
        "url": "https://arxiv.org/abs/2309.00001",
        "publishedAt": "2023-09-01T00:00:00Z",
        "authors": ["Background Author"],
        "summary": "An older cache design provides background, not a recent result.",
        "fullText": {
            "status": "available",
            "url": "https://arxiv.org/pdf/2309.00001",
            "format": "pdf",
            "blocks": [],
        },
    }
    report["papers"].append(background)
    report["review"]["status"] = "needs_review"
    report["paperReview"] = {"status": "approved", "notice": "仅已签署论文卡通过本轮审查。"}
    report["paperCoverage"] = {
        "status": "complete",
        "recent": {"fetched": 3, "accepted": 1, "fullTextRead": 1, "status": "complete"},
        "background": {"fetched": 2, "accepted": 1, "fullTextRead": 0, "status": "limited"},
        "supplementRounds": [{"reason": "补充背景"}],
        "searchTerms": ["cache migration", "paged attention"],
    }
    return report


def cjk_font():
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
    return font


def test_periods_and_independent_paper_review_are_explicit_without_changing_pr_order():
    report = paper_report()
    before = deepcopy(report)
    document = html_report(report)
    assert report == before
    assert document.index("<h2>PR 进展") < document.index("<h2>相关论文")
    recent = document.split('id="papers-group"', 1)[1].split('id="background-papers-group"')[0]
    background = document.split('id="background-papers-group"', 1)[1].split('id="gaps"')[0]
    assert "近期论文（本期首次提交）" in recent
    assert "Cache migration" in recent and "Classic Cache Design" not in recent
    assert "经典与背景（早于本期，不计近期进展）" in background
    assert "Classic Cache Design" in background
    assert "论文独立审查：通过" in document
    assert "近期论文：获取 3 篇 · 纳入 1 篇 · 全文精读 1 篇" in document
    assert "经典与背景：获取 2 篇 · 纳入 1 篇 · 全文精读 0 篇" in document
    assert "论文独立补查 1 轮" in document
    assert report["review"]["status"] == "needs_review"
    assert reader_sources(report)["classic-cache"]["period"] == "background"
    assert [group[0] for group in query_evidence_groups(report)] == [
        "papers",
        "background-papers",
        "pull-requests",
    ]


def test_approved_card_shows_grounded_findings_conditions_and_reading_route_safely():
    report = paper_report()
    card = report["papers"][0]["readingCard"]
    card["method"] += " <script>source text</script>"
    document = html_report(report)
    assert "作者 First Author、Second Author" in document
    for value in [
        "全文已获取 · 全文精读通过",
        "研究问题",
        card["problem"],
        "作者结果",
        card["findings"][0]["claim"],
        "第 3 页 · 4. Evaluation · 原文块 p3-method",
        card["findings"][0]["quote"],
        "适用条件",
        card["limitations"],
        card["transfer"],
        "先读方法第 3 节",
        "图像与表格未进行视觉解读",
        "图 2 尚未视觉核对",
        'href="https://arxiv.org/html/2611.00001v1"',
    ]:
        assert value in document
    assert "<script>source text</script>" not in document
    assert "&lt;script&gt;source text&lt;/script&gt;" in document


@pytest.mark.parametrize("card_status", [None, "needs_review", "unavailable"])
def test_download_without_approved_reading_never_claims_full_text_read(card_status):
    report = paper_report()
    report["papers"] = [report["papers"][1]]
    if card_status:
        report["papers"][0]["readingCard"] = {
            "status": card_status,
            "accessLevel": "full_text_read",
            "problem": "UNAPPROVED MODEL PROSE",
        }
    document = html_report(report)
    assert "全文已获取 · 精读未完成" in document
    assert "全文精读通过" not in document
    assert "UNAPPROVED MODEL PROSE" not in document
    assert "作者结果" not in document
    assert report["papers"][0]["summary"] in document


@pytest.mark.parametrize(
    ("access", "full_status", "expected"),
    [
        ("full_text_partial", "partial", "部分全文精读通过（不代表全文已读）"),
        ("abstract_only", "unavailable", "摘要研读通过（非全文精读）"),
        ("full_text_read", "unavailable", "全文未获取 · 精读未完成"),
    ],
)
def test_partial_and_abstract_access_are_not_presented_as_completed_full_reading(
    access, full_status, expected
):
    report = paper_report()
    report["papers"] = [report["papers"][0]]
    report["papers"][0]["readingCard"]["accessLevel"] = access
    report["papers"][0]["fullText"]["status"] = full_status
    document = html_report(report)
    assert expected in document
    assert " · 全文精读通过" not in document


def test_legacy_metadata_still_renders_and_background_citations_resolve():
    report = with_verification(workflow_report())
    document = html_report(report)
    assert "首次提交于 2026-11-21" in document
    assert report["papers"][0]["summary"] in document
    assert "作者结果" not in document
    assert "论文独立审查" not in document
    report = paper_report()
    report["sections"][0]["sourceIds"] = ["classic-cache"]
    document = html_report(report)
    analysis = document.split('id="research-analysis"', 1)[1].split('id="pull-requests"')[0]
    assert 'href="https://arxiv.org/abs/2309.00001"' in analysis


def test_factual_support_and_long_block_child_locations_keep_original_page_and_section():
    report = paper_report()
    paper = report["papers"][0]
    paper["fullText"]["blocks"][0]["text"] = "original text" * 3000
    child_id = "p3-method:chars-12000-24000"
    paper["readingCard"]["findings"][0]["blockId"] = child_id
    paper["readingCard"]["support"] = [
        {"field": "method", "blockId": child_id, "quote": "an exact method quote"}
    ]
    report["paperCoverage"]["queries"] = [{"period": "background", "query": 'ti:"paged attention"'}]
    document = html_report(report)
    assert f"第 3 页 · 4. Evaluation · 原文块 {child_id}" in document
    assert "an exact method quote" in document
    assert "可借鉴点（建议）" in document and "阅读路线（建议）" in document
    assert "经典与背景检索式：" in document


def test_pdf_uses_same_paper_cards_and_access_disclosures(tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    from reportlab.platypus import SimpleDocTemplate

    paragraphs = []

    def capture_build(self, story, **kwargs):
        paragraphs.extend(getattr(item, "text", "") for item in story)

    monkeypatch.setattr(SimpleDocTemplate, "build", capture_build)
    report = paper_report()
    render_pdf(report, tmp_path / "papers.pdf", font_path=cjk_font())
    document = "\n".join(paragraphs)
    for value in [
        "近期论文（本期首次提交）",
        "经典与背景（早于本期，不计近期进展）",
        "论文独立审查：通过",
        "全文精读通过",
        "全文已获取 · 精读未完成",
        "第 3 页 · 4. Evaluation · 原文块 p3-method",
        report["papers"][0]["readingCard"]["findings"][0]["quote"],
        "图像与表格未进行视觉解读",
        '<link href="https://arxiv.org/pdf/2309.00001"',
    ]:
        assert value in document
    assert document.index("PR 进展") < document.index("相关论文")


def test_download_links_retain_existing_public_http_url_safety(tmp_path):
    report = paper_report()
    report["papers"][0]["fullText"]["url"] = "javascript:alert(1)"
    with pytest.raises(ValueError, match="public HTTP"):
        html_report(report)
    pytest.importorskip("reportlab")
    with pytest.raises(ValueError, match="public HTTP"):
        render_pdf(report, tmp_path / "unsafe.pdf", font_path=cjk_font())
