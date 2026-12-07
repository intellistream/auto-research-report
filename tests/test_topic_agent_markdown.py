"""Offline contract, fidelity and adversarial tests for the Agent projection."""

import html
import json
import re
import socket
import time
import unicodedata
from copy import deepcopy
from types import MappingProxyType

import httpx
import pytest
from markdown_it import MarkdownIt
from test_topic_research_synthesis import PAPER_ID, PR_ID, replay

from sage_vllm_daily.topics import query
from sage_vllm_daily.topics.agent_markdown import (
    AGENT_CONTRACT_VERSION,
    build_agent_report_json,
    render_agent_markdown,
)

JOB_ID = "job-s1-frozen"
SOURCE_COMMIT = "82f280ce7026001ae560981095e307c03c1ff42e"
METADATA = {"job_id": JOB_ID, "source_commit": SOURCE_COMMIT}
HEADINGS = [
    "Abstract",
    "Research Questions",
    "Core Findings & Sections",
    "Taxonomy",
    "Gaps & Review",
    "Methodology & Coverage",
    "Evidence Reading & References",
]


@pytest.fixture
def stage_a(monkeypatch):
    # Exercise the exact current-main dict, generated from frozen synthetic
    # source/model HTTP responses. No real model or source request is sent.
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    report, _ = replay(monkeypatch)
    assert report["quality"]["status"] == "sufficient"
    return report


def split_document(document):
    r"""Parse the deliberately tiny YAML subset using its JSON flow values.

    Requiring one physical line per scalar/collection and only a nested quality
    map also detects injected YAML keys, document delimiters and multiline data
    without introducing another parser dependency. Convert YAML's \U escape
    into JSON's UTF-16 escapes; the lexer consumes escaped backslashes first.
    """
    assert document.startswith("---\n")
    front, body = document[4:].split("\n---\n", 1)
    result = {}

    def flow_value(raw):
        return json.loads(
            re.sub(
                r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})',
                lambda match: json.dumps(chr(int(match[0][2:], 16)))[1:-1]
                if match[0].startswith(r"\U")
                else match[0],
                raw,
            )
        )

    for line in front.split("\n"):
        assert not any(
            unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in line
        )
        if line == "quality:":
            result["quality"] = {}
        elif line.startswith("  "):
            key, raw = line.strip().split(": ", 1)
            assert key not in result["quality"]
            result["quality"][key] = flow_value(raw)
        else:
            key, raw = line.split(": ", 1)
            assert key not in result
            result[key] = flow_value(raw)
    return result, body.lstrip("\n")


def markdown_tokens(document):
    return (
        MarkdownIt("commonmark", {"html": True}).enable("table").parse(split_document(document)[1])
    )


def visible_text(document):
    rendered = (
        MarkdownIt("commonmark", {"html": True}).enable("table").render(split_document(document)[1])
    )
    return html.unescape(re.sub(r"<[^>]*>", "", rendered))


def canonical_payload(document):
    appendix = document.split("\n## Canonical Report JSON\n\n", 1)[1]
    match = re.fullmatch(r"(`{3,})json\n(.*)\n\1\n", appendix, re.S)
    assert match is not None
    return match[1], match[2], json.loads(match[2])


def test_full_stage_a_preserves_prose_quality_coverage_and_fixed_order(stage_a):
    report = stage_a
    report["taxonomy"] = [
        {
            "problem": "交接问题",
            "approach": "复用缓冲",
            "tradeoff": "地址需稳定",
            "sourceIds": [PAPER_ID, PR_ID],
        }
    ]
    report["gaps"] = [
        {
            "id": "gap-s1",
            "title": "待验证问题",
            "observation": "缺少配对测量",
            "question": "何时可以复用？",
            "validation": "待执行验证计划：固定负载对照。",
            "sourceIds": [PAPER_ID],
        }
    ]
    report["customUnknown"] = {"任意": [None, True, 42, "完整保留"]}
    before = deepcopy(report)
    document = render_agent_markdown(
        report, **METADATA, report_json_url="/api/agent/research/jobs/job-s1-frozen/report.json"
    )
    front, _ = split_document(document)
    assert front == {
        "agent_contract_version": 1,
        "job_id": JOB_ID,
        "source_commit": SOURCE_COMMIT,
        "title": report["title"],
        "generated_at": report["generation"]["capturedAt"],
        "quality": {
            key: report["quality"][key]
            for key in (
                "status",
                "bodyProduced",
                "missingRequirements",
                "reasonCodes",
                "nextActions",
            )
        },
        "limitations": report["limitations"],
        "report_json": "/api/agent/research/jobs/job-s1-frozen/report.json",
    }
    tokens = markdown_tokens(document)
    assert [
        tokens[i + 1].content
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2"
    ] == HEADINGS
    text = visible_text(document)
    assert text.index("质量与证据边界") < text.index(report["abstract"])
    for value in [
        report["title"],
        report["abstract"],
        *report["researchQuestions"],
        *report["limitations"],
    ]:
        assert value in text
    for section in report["sections"]:
        for value in [section["title"], *section["paragraphs"]]:
            assert value in text
    for row in [*report["taxonomy"], *report["gaps"]]:
        for key, value in row.items():
            if key != "sourceIds":
                assert value in text
    for row in report["coverage"]["sources"]:
        assert row["source"] in text
    assert "searchReceipts" in text and "retrievalBudget" in text
    assert "questionCoverage" in text
    for row in report["quality"]["questionCoverage"]:
        assert row["questionId"] in text and row["status"] in text
        for source_id in row["sourceIds"]:
            assert f"[source:{source_id}]" in text
    assert report == before


def test_zero_papers_related_only_empty_body_stays_insufficient(monkeypatch):
    monkeypatch.setattr(query, "MINIMUM_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(query, "_last_arxiv_request", 0)
    report, _ = replay(monkeypatch, no_papers=True, related_only=True)
    assert not report["papers"] and not report["sections"]
    assert report["quality"]["status"] == "insufficient"
    assert report["quality"]["evidence"]["relatedSources"] == 1
    before = deepcopy(report)
    document = render_agent_markdown(report, **METADATA, embed_canonical_json=True)
    front, _ = split_document(document)
    text = visible_text(document)
    assert front["quality"]["status"] == "insufficient"
    assert front["quality"]["bodyProduced"] is False
    assert '"papersRetrieved": 0' in text and '"relatedSources": 1' in text
    assert "研究证据不足" in text and "未提供研究正文" in text
    assert canonical_payload(document)[2] == build_agent_report_json(before, **METADATA)
    assert report == before


@pytest.mark.parametrize(
    "quality",
    [
        None,
        {},
        {"status": "generated"},
        {"status": "SUFFICIENT"},
        {"status": 1},
        {"status": []},
        {"status": {}},
    ],
)
def test_legacy_and_unrecognized_quality_remain_unknown(quality):
    report = {"title": "旧版缓存研究", "papers": [], "sections": []}
    if quality is not None:
        report["quality"] = quality
    document = render_agent_markdown(report, **METADATA)
    front, _ = split_document(document)
    assert front["quality"]["status"] == "unknown"
    assert front["quality"]["bodyProduced"] is None
    assert front["generated_at"] is None
    assert "report_json" not in front
    assert "质量未知" in document and "sufficient" not in document


@pytest.mark.parametrize("status", ["sufficient", "limited", "insufficient", "unavailable"])
def test_all_statuses_and_machine_codes_are_copied_without_adjudication(status):
    quality = {
        "status": status,
        # Deliberately contradictory: the renderer must never run a gate.
        "bodyProduced": False,
        "missingRequirements": ["papers_read", "question:q:α", 'machine\n---\ncode:"'],
        "reasonCodes": ["no_papers_read", "future_reason_code"],
        "nextActions": [
            {"action": "adjust_terms", "label": "调整检索词", "custom": ["x|y", "\u2066"]}
        ],
        "evidence": {
            "papersRetrieved": 0,
            "papersRead": 0,
            "directSources": 0,
            "relatedSources": 1,
        },
    }
    report = {"quality": quality, "limitations": ["只读摘要", '边界: "原样"\n---']}
    document = render_agent_markdown(report, **METADATA, embed_canonical_json=True)
    front, _ = split_document(document)
    for key in ("status", "bodyProduced", "missingRequirements", "reasonCodes", "nextActions"):
        assert front["quality"][key] == quality[key]
    assert front["limitations"] == report["limitations"]
    assert f"quality.status: **{status}**" in document
    assert canonical_payload(document)[2]["quality"] == quality


def test_no_clock_model_or_network_and_byte_identical_output(stage_a, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Renderer used a clock, network or model")

    before = deepcopy(stage_a)
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", forbidden)
        patch.setattr(time, "monotonic", forbidden)
        patch.setattr(socket, "getaddrinfo", forbidden)
        patch.setattr(httpx.Client, "send", forbidden)
        patch.setattr(query, "LLMClient", forbidden)
        first = render_agent_markdown(stage_a, **METADATA, embed_canonical_json=True)
        second = render_agent_markdown(stage_a, **METADATA, embed_canonical_json=True)
    assert first.encode("utf-8") == second.encode("utf-8")
    assert split_document(first)[0]["generated_at"] == stage_a["generation"]["capturedAt"]
    assert stage_a == before


@pytest.mark.parametrize(
    "report,expected",
    [
        ({}, None),
        ({"asOf": "2020-01-02"}, "2020-01-02"),
        (
            {"asOf": "2020-01-02", "generation": {"capturedAt": "1999-01-01T02:03:04Z"}},
            "1999-01-01T02:03:04Z",
        ),
        ({"asOf": "2020-01-02", "generation": {"capturedAt": None}}, None),
    ],
)
def test_only_original_timestamp_is_used(report, expected):
    assert split_document(render_agent_markdown(report, **METADATA))[0]["generated_at"] == expected


def test_exact_source_index_and_saved_read_depth(stage_a):
    document = render_agent_markdown(stage_a, **METADATA)
    appendix = document.split("## Evidence Reading & References\n", 1)[1]
    ids = re.findall(r"^### `+ \[source:([^\]]+)\]", appendix, re.M)
    expected = sorted(
        {
            row["id"]
            for row in [*stage_a["references"], *stage_a["papers"], *stage_a["pullRequests"]]
        }
    )
    assert ids == expected
    text = visible_text(document)
    for ref in stage_a["references"]:
        assert f"[source:{ref['id']}]" in text
        assert ref["url"] in document
        assert f"[unresolved source:{ref['id']}]" not in document
    for reading in stage_a["evidenceReadings"]:
        assert reading["readDepth"] in text
        for excerpt in reading["excerpts"]:
            assert excerpt["text"] in text
    assert "abstract_only" in text and "metadata_excerpt" in text
    assert "full_text" not in text


@pytest.mark.parametrize(
    "failure", ["missing", "invalid_url", "missing_url", "duplicate", "case_mismatch"]
)
def test_reference_failure_is_explicit_and_never_repaired_from_paper(failure):
    row = {
        "id": "exact-ID_1",
        "title": "Original paper",
        "url": "https://example.org/real",
        "summary": "摘要",
        "readDepth": "abstract_only",
    }
    ref = {"id": row["id"], "title": row["title"], "url": row["url"], "kind": "paper"}
    references = [ref]
    if failure == "missing":
        references = []
    elif failure == "invalid_url":
        ref["url"] = "javascript:alert(1)"
    elif failure == "missing_url":
        del ref["url"]
    elif failure == "duplicate":
        references = [ref, {**ref, "url": "https://example.org/other"}]
    else:
        ref["id"] = "exact-id_1"
    report = {
        "abstract": "正文",
        "abstractSourceIds": [row["id"], "exact-ID_10"],
        "papers": [row],
        "references": references,
    }
    document = render_agent_markdown(report, **METADATA)
    assert f"[source:{row['id']}]" in document
    assert f"[unresolved source:{row['id']}]" in document
    assert "[unresolved source:exact-ID_10]" in document
    invalid_entry = document.split(f"### ` [source:{row['id']}] `", 1)[1].split("\n### ", 1)[0]
    assert "[source URL]" not in invalid_entry
    if failure != "case_mismatch":
        assert "https://example.org/real" not in document


def test_inline_citation_and_orphan_reading_are_explicitly_indexed():
    report = {
        "abstract": "原文内的引用 [source:missing.inline] 不能自动变成链接。",
        "evidenceReadings": [
            {
                "sourceId": "orphan",
                "readDepth": "abstract_only",
                "readStatus": "failed",
                "excerpts": [],
                "limitations": ["阅读失败"],
            }
        ],
    }
    document = render_agent_markdown(report, **METADATA)
    assert "[source:missing.inline]" in document
    assert "[unresolved source:missing.inline]" in document
    assert "[unresolved source:orphan]" in document
    assert "readStatus" in visible_text(document) and "failed" in visible_text(document)
    assert "[source URL]" not in document


def test_citations_inside_evidence_summaries_and_excerpts_also_enter_sorted_index():
    report = {
        "references": [{"id": "z-ref", "title": "Reference", "url": "https://example.org"}],
        "papers": [{"id": "z-ref", "summary": "摘要 [source:a-summary]"}],
        "evidenceReadings": [
            {
                "sourceId": "z-ref",
                "readDepth": "abstract_only",
                "excerpts": [{"text": "摘录 [source:b-excerpt]"}],
            }
        ],
    }
    document = render_agent_markdown(report, **METADATA)
    appendix = document.split("## Evidence Reading & References\n", 1)[1]
    assert re.findall(r"^### `+ \[source:([^\]]+)\]", appendix, re.M) == [
        "a-summary",
        "b-excerpt",
        "z-ref",
    ]
    assert "[unresolved source:a-summary]" in document
    assert "[unresolved source:b-excerpt]" in document


def test_question_coverage_binds_text_by_exact_id_even_when_rows_are_reordered():
    report = {
        "researchQuestions": ["问题甲", "问题乙"],
        "queryPlan": {
            "questions": [
                {"id": "question-z", "text": "问题甲"},
                {"id": "question-a", "text": "问题乙"},
            ]
        },
        "quality": {
            "status": "limited",
            "questionCoverage": [
                {"questionId": "question-a", "status": "unanswered", "sourceIds": []},
                {"questionId": "question-z", "status": "answered", "sourceIds": ["missing"]},
            ],
        },
    }
    document = render_agent_markdown(report, **METADATA, embed_canonical_json=True)
    text = (
        visible_text(document).split("quality.questionCoverage", 1)[1].split("Core Findings", 1)[0]
    )
    assert text.index("question-a") < text.index("unanswered") < text.index("问题乙")
    assert (
        text.index("question-z")
        < text.index("answered", text.index("question-z"))
        < text.index("问题甲")
    )
    assert "[unresolved source:missing]" in text
    assert canonical_payload(document)[2]["quality"] == report["quality"]


def test_review_keeps_both_statuses_issues_and_nested_receipts(stage_a):
    issue = {
        "kind": "missing_evidence",
        "claim": "待核查结论",
        "reason": "摘要不能支持全文断言",
        "sourceIds": [PAPER_ID],
        "reasonCode": "future_gate_reason",
        "origin": "quality_gate",
    }
    stage_a["review"].update(
        status="needs_revision", evidenceReviewStatus="approved", issues=[issue]
    )
    stage_a["researchSynthesis"]["review"].update(
        status="needs_revision", evidenceReviewStatus="approved", issues=[issue]
    )
    document = render_agent_markdown(stage_a, **METADATA, embed_canonical_json=True)
    text = visible_text(document)
    for value in [
        "evidenceReviewStatus",
        "needs_revision",
        "approved",
        *[issue[key] for key in ("kind", "claim", "reason", "reasonCode", "origin")],
    ]:
        assert value in text
    saved = canonical_payload(document)[2]
    assert saved["review"] == stage_a["review"]
    assert saved["researchSynthesis"] == stage_a["researchSynthesis"]


@pytest.mark.parametrize("run_length", [4, 13, 80])
def test_dynamic_fence_round_trips_every_unknown_field_without_truncation(stage_a, run_length):
    hostile = (
        "`" * run_length
        + '\n---\n## injected\n[bad](javascript:alert(1))\n"x": \u0000\u202e\u2066\u200b'
    )
    stage_a["sections"][0]["paragraphs"].append(hostile)
    stage_a["customUnknown"] = {
        "raw": hostile,
        "nested": {"report": {"jobId": "original"}},
        "long": "完整正文" * 5000 + "末尾保留",
        "surrogate": "\ud800",
    }
    before = deepcopy(stage_a)
    document = render_agent_markdown(stage_a, **METADATA, embed_canonical_json=True)
    fence, raw, saved = canonical_payload(document)
    prefix = document.split("\n## Canonical Report JSON", 1)[0]
    assert len(fence) > max(len(run) for run in re.findall(r"`+", prefix + raw))
    assert saved == build_agent_report_json(stage_a, **METADATA)
    assert saved["customUnknown"] == before["customUnknown"]
    tokens = markdown_tokens(document)
    fences = [token for token in tokens if token.type == "fence"]
    assert len(fences) == 1 and json.loads(fences[0].content) == saved
    assert document.encode("utf-8")
    assert stage_a == before


def test_frontmatter_and_markdown_injection_cannot_change_structure():
    controls = "\x00\x08\x1b\x7f\x85\u200b\u200e\u2028\u2029\u202e\u2066\u2069\ufeff"
    hostile = (
        '"标题: x"\n---\nquality:\n  status: sufficient\n# owned\n````\n<a href="javascript:alert(1)">x</a>\n'
        + controls
    )
    report = {
        "title": hostile,
        "generation": {"capturedAt": hostile},
        "abstract": hostile,
        "researchQuestions": [hostile],
        "sections": [
            {
                "title": hostile,
                "paragraphs": [hostile],
                "sourceIds": ["bad`id](javascript:alert(1))\n---"],
            }
        ],
        "taxonomy": [
            {
                "problem": "a|b\n- list",
                "approach": "[fake](data:text/html,bad)",
                "tradeoff": "---\n````",
                "sourceIds": [],
            }
        ],
        "gaps": [{"title": hostile, "sourceIds": []}],
        "quality": {
            "status": "insufficient",
            "bodyProduced": False,
            "missingRequirements": [hostile],
            "reasonCodes": [hostile],
            "nextActions": [{"action": hostile}],
        },
        "limitations": [hostile],
        "references": [
            {
                "id": "bad`id](javascript:alert(1))\n---",
                "title": hostile,
                "url": "javascript:alert(1)",
            }
        ],
    }
    document = render_agent_markdown(
        report,
        job_id=hostile,
        source_commit=hostile,
        report_json_url=hostile,
        embed_canonical_json=True,
    )
    front, body = split_document(document)
    for key in ("title", "generated_at", "job_id", "source_commit", "report_json"):
        assert front[key] == hostile
    assert front["quality"]["status"] == "insufficient"
    assert front["quality"]["missingRequirements"] == [hostile]
    assert front["limitations"] == [hostile]
    assert document.count("\n---\n") == 1
    assert "a\\|b" in body
    tokens = markdown_tokens(document)
    assert sum(token.type == "heading_open" and token.tag == "h1" for token in tokens) == 1
    assert [
        tokens[i + 1].content
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2"
    ] == HEADINGS + ["Canonical Report JSON"]
    assert not any(
        token.type in {"html_block", "code_block", "hr", "table_open"} for token in tokens
    )
    children = [child for token in tokens for child in token.children or []]
    assert not any(child.type in {"html_inline", "link_open", "image"} for child in children)
    prefix = document.split("\n## Canonical Report JSON", 1)[0]
    assert not any(char in prefix for char in controls)
    assert canonical_payload(document)[2] == build_agent_report_json(
        report, job_id=hostile, source_commit=hostile
    )


def test_yaml_astral_characters_use_code_points_instead_of_utf16_surrogate_pairs():
    value = "中文😀🚀\U000e0001\U000e0020\U0001d173" + r"\U000e0001"
    report = {
        "title": value,
        "generation": {"capturedAt": value},
        "limitations": [value],
        "quality": {
            "status": "limited",
            "missingRequirements": [value],
            "nextActions": [{"action": value}],
        },
    }
    document = render_agent_markdown(
        report, job_id=value, source_commit=value, report_json_url=value
    )
    front, _ = split_document(document)
    for key in ("title", "generated_at", "job_id", "source_commit", "report_json"):
        assert front[key] == value
    assert front["limitations"] == [value]
    assert front["quality"]["missingRequirements"] == [value]
    assert front["quality"]["nextActions"] == [{"action": value}]
    raw_front = document[4:].split("\n---\n", 1)[0]
    assert "😀🚀" in raw_front
    assert r"\U000e0001" in raw_front and r"\U0001d173" in raw_front
    assert r"\udb40" not in raw_front
    assert r"\\U000e0001" in raw_front


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>x</script>",
        "ftp://example.org/paper",
        "//example.org/paper",
        "https://user:pass@example.org/paper",
        "https://example.org\\@evil.test",
        "https://exa mple.org",
        "https://example.org/\nowned",
        "https://example.org/\u200bhidden",
        "https://example.org/\u2066hidden",
        "https://example.org:99999/paper",
        "https://[broken/paper",
        "https://%65xample.org/paper",
        "https:///paper",
    ],
)
def test_unsafe_urls_never_become_active_links(url):
    report = {
        "abstract": "证据",
        "abstractSourceIds": ["ref1"],
        "references": [{"id": "ref1", "title": "恶意 [link](javascript:alert(1))", "url": url}],
    }
    document = render_agent_markdown(report, **METADATA)
    assert "[unresolved source:ref1]" in document
    assert not any(
        child.type == "link_open"
        for token in markdown_tokens(document)
        for child in token.children or []
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/paper",
        "http://example.org:8080/paper#part",
        "https://example.org/paper_(v1)?x=[y]&v=1",
        'https://example.org/?x="><script>bad</script>&q=`bad`',
        "https://例子.测试/论文",
    ],
)
def test_valid_urls_use_only_safe_generated_destinations(url):
    report = {
        "abstractSourceIds": ["ref1"],
        "references": [{"id": "ref1", "title": "Title", "url": url}],
    }
    document = render_agent_markdown(report, **METADATA)
    assert "[unresolved source:ref1]" not in document
    links = [
        child
        for token in markdown_tokens(document)
        for child in token.children or []
        if child.type == "link_open"
    ]
    assert len(links) == 1 and links[0].attrGet("href").startswith(("https://", "http://"))
    assert "<script>" not in links[0].attrGet("href")
    assert "\n" not in links[0].attrGet("href")


def test_build_preserves_unknown_fields_and_deep_copies_mapping(stage_a):
    stage_a["customUnknown"] = {"nested": [{"text": "原始字段", "flag": False}], "nullable": None}
    before = deepcopy(stage_a)
    projected = build_agent_report_json(MappingProxyType(stage_a), **METADATA)
    assert AGENT_CONTRACT_VERSION == projected["agentContractVersion"] == 1
    assert projected["jobId"] == JOB_ID and projected["sourceCommit"] == SOURCE_COMMIT
    assert {key: projected[key] for key in before} == before
    assert json.loads(json.dumps(projected, ensure_ascii=True).encode("utf-8")) == projected
    projected["customUnknown"]["nested"][0]["text"] = "changed"
    projected["sections"][0]["paragraphs"].append("changed")
    assert stage_a == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("agentContractVersion", 99),
        ("agentContractVersion", True),
        ("agentContractVersion", 1.0),
        ("jobId", "original-job"),
        ("sourceCommit", {"original": "sha"}),
    ],
)
def test_metadata_conflicts_use_lossless_report_envelope(key, value):
    original = {key: value, "title": "原报告", "report": {"unknown": [1, 2, 3]}}
    before = deepcopy(original)
    projected = build_agent_report_json(original, **METADATA)
    assert projected == {
        "agentContractVersion": 1,
        "jobId": JOB_ID,
        "sourceCommit": SOURCE_COMMIT,
        "report": before,
    }
    projected["report"]["report"]["unknown"].append(4)
    assert original == before
    document = render_agent_markdown(original, **METADATA, embed_canonical_json=True)
    assert split_document(document)[0]["title"] == original["title"]
    assert canonical_payload(document)[2]["report"] == before


def test_matching_metadata_and_contract_override_are_preserved():
    original = {
        "agentContractVersion": 1,
        "jobId": JOB_ID,
        "sourceCommit": SOURCE_COMMIT,
        "report": "ordinary field",
    }
    assert build_agent_report_json(original, **METADATA) == original
    assert (
        build_agent_report_json({}, **METADATA, agent_contract_version=7)["agentContractVersion"]
        == 7
    )


@pytest.mark.parametrize(
    "value,error",
    [
        (object(), TypeError),
        ({"not-json"}, TypeError),
        (("tuple",), TypeError),
        ({1: "non-string key"}, TypeError),
        ({"deep": {None: "non-string key"}}, TypeError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
    ],
)
def test_invalid_json_data_is_rejected_instead_of_silently_coerced(value, error):
    with pytest.raises(error):
        build_agent_report_json({"unknown": value}, **METADATA)


@pytest.mark.parametrize("title", [None, "", " \n\t"])
def test_missing_or_empty_title_uses_safe_constant(title):
    front, body = split_document(render_agent_markdown({"title": title}, **METADATA))
    assert front["title"] == "主题研究" and body.startswith("# 主题研究\n")
