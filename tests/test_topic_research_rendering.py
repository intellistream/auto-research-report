"""Frozen public technical examples for matching JSON, HTML and PDF output."""

import json
from copy import deepcopy
from html import escape
from pathlib import Path

import httpx
import pytest
from test_topic_research_synthesis import PUBLIC_QUERY, replay, response

from sage_vllm_daily.agents.harness import LLMClient
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.model_budget import CountedModel
from sage_vllm_daily.topics.pdf import render_pdf
from sage_vllm_daily.topics.query_plan import build_query_plan
from sage_vllm_daily.topics.report_title import fallback_short_title, generate_short_title
from sage_vllm_daily.topics.reports import digest, html_report
from sage_vllm_daily.topics.verification import Deadline


@pytest.fixture(autouse=True)
def frozen_pacing(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)


@pytest.fixture
def pdf_text(tmp_path):
    pytest.importorskip("reportlab")
    reader = pytest.importorskip("pypdf").PdfReader
    font = next(
        (
            path
            for path in (
                Path("C:/Windows/Fonts/simhei.ttf"),
                Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
                Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
            )
            if path.is_file()
        ),
        None,
    )
    if font is None:
        pytest.skip("A Chinese TrueType font is required for PDF text verification")

    def render(report):
        output = render_pdf(report, tmp_path / "report.pdf", font_path=font)
        assert output.read_bytes().startswith(b"%PDF-") and output.stat().st_size > 1000
        document = reader(output)
        text = "\n".join(page.extract_text() for page in document.pages)
        for page in document.pages:
            for annotation in page.get("/Annots", []):
                action = annotation.get_object().get("/A", {})
                if action.get("/URI"):
                    assert str(action["/URI"]).startswith(("https://", "http://"))
        return text

    return render


def compact(text):
    return "".join(text.split())


def title_report():
    return {
        "query": "【全流程测试】我之前在研究 Prefill Decode KV cache",
        "queryPlan": build_query_plan(PUBLIC_QUERY).model_dump(),
        "quality": {"bodyProduced": True},
        "abstract": "Prefill 处理提示词，Decode 复用 KV Cache；缺少配对测量。",
        "sections": [{"title": "缓存交接机制与证据边界", "paragraphs": ["数据来自摘要。"]}],
    }


def test_frozen_report_json_html_pdf_preserve_same_title_and_full_body(monkeypatch, pdf_text):
    original = "  Prefill Decode KV cache  "
    report, calls = replay(monkeypatch, query_text=original)
    snapshot = deepcopy(report)
    assert report["titleGeneration"] == {"status": "generated", "reason": "body_excerpt"}
    assert len(report["title"]) <= 32
    assert report["query"] == report["queryPlan"]["originalQuery"] == original
    assert report["quality"]["status"] == "sufficient"
    assert report["researchProcess"]["model_attempts"] == len(calls) == 6
    assert calls[-1][0] == "title"
    assert report["version"] == digest({k: v for k, v in report.items() if k != "version"})
    for field in ("title", "titleGeneration"):
        changed = deepcopy(report)
        changed[field] = "changed"
        assert digest({k: v for k, v in changed.items() if k != "version"}) != report["version"]
    saved = json.loads(json.dumps(report, ensure_ascii=False))
    html = html_report(saved)
    pdf = compact(pdf_text(saved))
    expected = [saved["title"], saved["abstract"], *saved["researchQuestions"]]
    for section in saved["sections"]:
        expected.extend([section["title"], *section["paragraphs"], *section["sourceIds"]])
    for text in expected:
        assert escape(text) in html
        assert compact(text) in pdf
    assert html.index(saved["abstract"]) < html.index('id="pull-requests"')
    assert pdf.index(compact(saved["abstract"])) < pdf.index("PR进展")
    assert html.index("检索与综合方法") > html.index('id="gaps"')
    assert pdf.index("检索与综合方法") > pdf.index("ResearchGap")
    assert report == snapshot


@pytest.mark.parametrize(
    "candidate",
    [
        "新标题\n缓存",
        "https://example.org",
        "www.example.org",
        "我之前在研究缓存",
        "【全流程测试】缓存研究",
        "x" * 33,
        "吞吐提升 99%",
        "新增突破已经验证",
        "缓存\u2028边界",
        "\u200b缓存机制",
        "缓存 · 研究调研报告",
        " Prefill",
        "<script>alert(1)</script>",
    ],
)
def test_invalid_titles_fallback_with_only_one_counted_attempt(candidate):
    calls = []
    deadline = Deadline()

    def respond(request):
        calls.append(request)
        return response({"title": candidate})

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as client:
        model = CountedModel(client, deadline)
        report = title_report()
        snapshot = deepcopy(report)
        title, receipt = generate_short_title(report, model, deadline)
        assert receipt["status"] == "fallback"
        assert title == fallback_short_title(report["query"], report["queryPlan"])
        assert len(title) <= 32 and "\n" not in title
        assert "http" not in title and "全流程测试" not in title and "我之前" not in title
        assert len(calls) == len(model.attempts) == 1
        assert report == snapshot


@pytest.mark.parametrize(
    "query_text",
    [
        "【全流程测试】我之前在研究很长的中文缓存机制" * 4,
        "我之前在研究 Prefill Decode KV cache",
        "https://example.org javascript:alert(1)",
        "\n\t🙂",
        "KV Cache " * 30,
    ],
)
def test_fallback_keywords_are_bounded_and_deterministic(query_text):
    title = fallback_short_title(query_text)
    assert title == fallback_short_title(query_text)
    assert 1 <= len(title) <= 32
    assert not any(
        item in title for item in ("\n", "\t", "https://", "javascript:", "我之前", "全流程测试")
    )


@pytest.mark.parametrize(
    "mode", ["unavailable", "exhausted", "deadline", "http_error", "token_budget"]
)
def test_title_budget_or_failure_preserves_body_without_extra_attempts(mode):
    deadline = Deadline()
    calls = []

    def respond(request):
        calls.append(request)
        result = response({"title": "Decode 复用 KV Cache"})
        if mode == "token_budget":
            payload = json.loads(result.content)
            payload["usage"]["total_tokens"] = 7000
            return httpx.Response(200, json=payload)
        return httpx.Response(503) if mode == "http_error" else result

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as client:
        model = CountedModel(client, deadline)
        if mode == "exhausted":
            model.attempts = [{"stage": "previous"} for _ in range(10)]
        if mode == "deadline":
            deadline.expires = deadline.started
        report = title_report()
        snapshot = deepcopy(report)
        title, receipt = generate_short_title(
            report, None if mode == "unavailable" else model, deadline
        )
        assert (
            receipt["status"] == ("generated" if mode == "token_budget" else "fallback")
            and len(title) <= 32
        )
        assert len(calls) == (1 if mode in {"http_error", "token_budget"} else 0)
        assert len(model.attempts) <= 10 and report == snapshot


@pytest.mark.parametrize("candidate", ["9%", "模型主题 https:example", "缓存 example.dev"])
def test_title_cannot_clip_numbers_or_retain_scheme_less_urls(candidate):
    deadline = Deadline()
    report = title_report()
    report["abstract"] += " 99%。模型主题 https:example 缓存 example.dev"
    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(lambda request: response({"title": candidate})),
        api_key="public-fixture-key",
    ) as client:
        title, receipt = generate_short_title(report, CountedModel(client, deadline), deadline)
    assert receipt["status"] == "fallback" and title != candidate


@pytest.mark.parametrize("after_call", [False, True])
def test_cancellation_propagates_before_or_after_title_without_retry(after_call):
    class ExecutionCancelled(RuntimeError):
        pass

    deadline = Deadline()
    calls = []

    def respond(request):
        calls.append(request)
        return response({"title": "Decode 复用 KV Cache"})

    def checkpoint():
        if not after_call or calls:
            raise ExecutionCancelled()

    with LLMClient(
        ModelConfig(base_url="https://model.example/v1", model="fixture-model"),
        transport=httpx.MockTransport(respond),
        api_key="public-fixture-key",
    ) as client:
        model = CountedModel(client, deadline, checkpoint)
        with pytest.raises(ExecutionCancelled):
            generate_short_title(title_report(), model, deadline, progress=checkpoint)
        assert len(calls) == int(after_call)


@pytest.mark.parametrize("title_status,title_output", [(503, "unused"), (200, "提升 99%")])
def test_title_failure_does_not_downgrade_approved_research(
    monkeypatch, title_status, title_output
):
    report, calls = replay(monkeypatch, title_status=title_status, title_output=title_output)
    assert report["titleGeneration"]["status"] == "fallback"
    assert report["quality"]["status"] == "sufficient" and report["review"]["status"] == "approved"
    assert report["abstract"] and len(report["sections"]) == 3
    assert report["researchProcess"]["model_attempts"] == len(calls) == 6


def test_tenth_attempt_finishes_body_and_title_falls_back(monkeypatch):
    report, calls = replay(
        monkeypatch,
        many_prs=True,
        verdicts=(False, True),
        query_text="Compare Prefill Decode and KV cache mechanisms",
    )
    assert report["researchProcess"]["model_attempts"] == len(calls) == 10
    assert report["quality"]["status"] == "sufficient" and report["sections"]
    assert report["titleGeneration"]["status"] == "fallback"
    assert not any(stage == "title" for stage, _ in calls)


@pytest.mark.parametrize(
    "status,label",
    [
        ("limited", "研究质量受限"),
        ("insufficient", "研究证据不足"),
        ("unavailable", "研究综合不可用"),
    ],
)
def test_quality_notice_precedes_body_and_keeps_pr_and_gaps(monkeypatch, pdf_text, status, label):
    report, _ = replay(monkeypatch)
    report["quality"].update(status=status, missingRequirements=["minimal_validation"])
    report["review"]["status"] = "needs_revision"
    report["gaps"] = [
        {
            "title": "缓存交接待验证线索",
            "observation": "缺少配对测量。",
            "question": "交接条件是否一致？",
            "validation": "固定输入对照。",
            "sourceIds": [],
        }
    ]
    html = html_report(report)
    pdf = compact(pdf_text(report))
    for output in (compact(html), pdf):
        assert output.index(label) < output.index(compact(report["abstract"]))
        assert "不能视为完整综述" in output and "待补齐：最小验证方案" in output
        assert "缓存交接待验证线索" in output and "待核查研究线索" in output
        assert compact(report["pullRequests"][0]["title"]) in output


def test_legacy_sparse_reports_and_taxonomy_appendices_render(pdf_text):
    old = {
        "title": "旧版缓存研究",
        "query": "KV cache",
        "papers": [],
        "pullRequests": [],
        "gaps": [],
    }
    assert "旧版缓存研究" in html_report(old) and "旧版缓存研究" in pdf_text(old)
    assert "研究质量未知" in html_report({}) and "研究质量未知" in pdf_text({})
    old.update(
        taxonomy=[
            {
                "problem": "缓存交接",
                "approach": "复用缓冲",
                "tradeoff": "地址需稳定",
                "sourceIds": [],
            }
        ],
        methodology={"scope": "公开摘要"},
        limitations=["未阅读全文"],
        references=[{"id": "ref1", "title": "公开缓存资料", "url": "https://example.org"}],
    )
    html, pdf = html_report(old), compact(pdf_text(old))
    assert html.index("地址需稳定") < html.index('id="pull-requests"')
    assert pdf.index("地址需稳定") < pdf.index("PR进展")
    for output in (html, pdf):
        assert output.index("公开摘要") > output.index("Research")
        assert output.index("未阅读全文") < output.index("公开缓存资料")


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        'https://example.org/?q="&x=<script>alert(1)</script>',
    ],
)
def test_html_and_pdf_escape_all_content_and_wrap_long_lines(monkeypatch, pdf_text, url):
    report, _ = replay(monkeypatch)
    payload = '<script>alert(1)</script> & < > "'
    for key in ("title", "query", "abstract"):
        report[key] = payload
    report["abstractSourceIds"] = ['bad-source"<script>']
    report["researchQuestions"] = [payload]
    report["sections"] = [
        {
            "title": payload,
            "paragraphs": [payload, "长中文行" * 500, "LongEnglishRun" * 300 + " end-of-body"],
            "sourceIds": ['bad-source"<script>'],
        }
    ]
    report["papers"][0].update(title=payload, summary=payload, url=url)
    report["pullRequests"][0].update(title=payload, summary=payload, repository=payload, url=url)
    report["prProgress"][0].update(
        problem=payload, optimization=payload, effects_and_limits=payload
    )
    report["references"] = [{"id": 'bad-source"<script>', "title": payload, "url": url}]
    report["gaps"] = [
        {
            "title": payload,
            "observation": payload,
            "question": payload,
            "validation": payload,
            "sourceIds": ['bad-source"<script>'],
        }
    ]
    report["taxonomy"] = [
        {"problem": payload, "approach": payload, "tradeoff": payload, "sourceIds": []}
    ]
    report["methodology"] = {"scope": payload}
    report["limitations"] = [payload]
    html = html_report(report)
    assert "<script>" not in html and escape(payload) in html
    assert 'href="javascript:' not in html and 'href="data:' not in html
    assert 'href="https://example.org/?q="' not in html
    pdf = compact(pdf_text(report))
    assert compact(payload) in pdf and "end-of-body" in pdf
