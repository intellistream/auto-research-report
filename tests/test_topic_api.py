"""Exercise HTTP job state and report delivery without calling upstream services."""

from threading import Event
from time import monotonic, sleep

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from sage_vllm_daily.topics.api import JOBS_PATH, create_app


def query_report(query, *, days, progress):
    progress("synthesizing")
    return {
        "query": query,
        "title": f"调研报告 {query}",
        "abstract": f"最近 {days} 天",
        "asOf": "2026-11-17",
        "version": "fixture",
        "revision": 1,
        "publication": {"notice": "自动调研草稿"},
        "methodology": {
            "type": "快速调研",
            "searchDate": "2026-11-17",
            "scope": "vLLM",
            "searchStrategy": "关键词",
            "synthesis": "摘要和 PR 描述",
            "inclusionCriteria": ["主题相关"],
            "exclusionCriteria": ["重复结果"],
        },
        "coverage": {
            "startDate": "2026-10-19",
            "endDate": "2026-11-17",
            "searchTerms": [query],
            "sources": [],
        },
        "synthesisStatus": "insufficient_evidence",
        "papers": [],
        "pullRequests": [],
        "references": [],
        "sections": [],
        "researchQuestions": [],
        "taxonomy": [],
        "gaps": [],
        "limitations": ["覆盖有限"],
    }


def await_job(client, path):
    until = monotonic() + 5
    while monotonic() < until:
        response = client.get(path)
        assert response.status_code == 200
        job = response.json()
        if job["status"] in {"complete", "failed"}:
            return job
        sleep(0.01)
    pytest.fail("job stayed in progress")


def test_query_report_routes_escape_content_and_return_downloads(monkeypatch):
    monkeypatch.setenv("RESEARCH_ALLOWED_ORIGINS", "https://example.test")

    def pdf_renderer(report, path):
        path.write_bytes(b"%PDF-test")

    with TestClient(create_app(query_report, pdf_renderer)) as client:
        cors = client.options(
            JOBS_PATH,
            headers={
                "Origin": "https://example.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert cors.headers["access-control-allow-origin"] == "https://example.test"
        submitted = client.post(JOBS_PATH, json={"query": "  KV <script>  "})
        assert submitted.status_code == 202
        job = await_job(client, submitted.headers["location"])
        assert job["status"] == "complete"

        html = client.get(job["report"]["html"])
        assert html.headers["content-type"] == "text/html; charset=utf-8"
        assert html.headers["content-disposition"].startswith("inline")
        assert (
            "frame-ancestors 'self' https://example.test" in html.headers["content-security-policy"]
        )
        assert "KV &lt;script&gt;" in html.text and "<script>" not in html.text
        assert "最近 30 天" in html.text

        pdf = client.get(job["report"]["pdf"] + "?download=1")
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.headers["content-disposition"].startswith("attachment")
        assert pdf.headers["cache-control"] == "no-store"
        assert pdf.content == b"%PDF-test"


def test_invalid_request_and_full_queue_are_rejected():
    release_worker = Event()

    def wait_query(query, *, days, progress):
        release_worker.wait(3)
        return query_report(query, days=days, progress=progress)

    with TestClient(create_app(wait_query)) as client:
        try:
            assert client.post(JOBS_PATH, content="query").status_code == 415
            assert client.post(JOBS_PATH, json={"query": "x" * 3000}).status_code == 413
            assert client.post(JOBS_PATH, json={"query": "  "}).status_code == 422
            assert client.post(JOBS_PATH, json={"query": "KV", "days": 366}).status_code == 422
            jobs = [client.post(JOBS_PATH, json={"query": "KV"}) for _ in range(4)]
            assert all(response.status_code == 202 for response in jobs)
            assert client.post(JOBS_PATH, json={"query": "KV"}).status_code == 429
            assert client.get(jobs[0].headers["location"] + "/report.html").status_code == 409
        finally:
            release_worker.set()


def test_pdf_failure_keeps_html_and_research_failure_hides_upstream_details():
    def missing_pdf(*args):
        raise ValueError("private font path")

    def unstable_query(query, *, days, progress):
        if query == "failure":
            raise RuntimeError("private upstream error")
        return query_report(query, days=days, progress=progress)

    with TestClient(create_app(unstable_query, missing_pdf)) as client:
        completed = client.post(JOBS_PATH, json={"query": "sparse", "days": 7})
        path = completed.headers["location"]
        job = await_job(client, path)
        assert job["status"] == "complete"
        assert list(job["report"]) == ["html"]
        assert client.get(path + "/report.pdf").status_code == 404

        failed = client.post(JOBS_PATH, json={"query": "failure"})
        job = await_job(client, failed.headers["location"])
        assert job["status"] == "failed"
        assert "report" not in job
        assert "private" not in job["error"]
