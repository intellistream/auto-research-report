"""Exercise HTTP job state and report delivery without calling upstream services."""

import runpy
from threading import Event
from time import monotonic, sleep

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from sage_vllm_daily.topics import (
    api,
    evidence_reading,
    query,
    query_plan,
    report_title,
    research_synthesis,
    verification,
)
from sage_vllm_daily.topics.api import JOBS_PATH, create_app
from sage_vllm_daily.topics.storage import ResearchStore


@pytest.fixture(autouse=True)
def isolated_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path / "research"))
    monkeypatch.delenv("RESEARCH_WEB_DIR", raising=False)


def test_legacy_prompt_imports_preserve_planning_and_pr_synthesis():
    assert query.PLAN_PROMPT is query_plan.PLAN_PROMPT
    assert query.SYNTHESIS_PROMPT != research_synthesis.SYNTHESIS_PROMPT


@pytest.mark.parametrize(
    "module,prompt",
    [
        (query, "PLAN_PROMPT"),
        (query, "SYNTHESIS_PROMPT"),
        (evidence_reading, "READING_PROMPT"),
        (research_synthesis, "SYNTHESIS_PROMPT"),
        (research_synthesis, "REVIEW_PROMPT"),
        (report_title, "TITLE_PROMPT"),
        (verification, "SUPPLEMENT_PROMPT"),
        (verification, "REVIEW_PROMPT"),
        (verification, "REVISION_PROMPT"),
    ],
)
def test_cache_version_changes_with_each_report_prompt(monkeypatch, module, prompt):
    monkeypatch.setattr(module, prompt, getattr(module, prompt) + "\nChanged prompt.")
    assert runpy.run_path(api.__file__)["CACHE_VERSION"] != api.CACHE_VERSION


def generated_report(query, *, days, progress):
    report = query_report(query, days=days, progress=progress)
    report["synthesisStatus"] = "generated"
    report["coverage"]["sources"] = [
        {"source": "arXiv", "status": "complete", "returned": 0, "note": "fixture"}
    ]
    report["generation"] = {"capturedAt": "2026-11-21T01:02:03Z"}
    return report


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
        assert job["stageHistory"] == ["searching", "synthesizing", "rendering"]

        html = client.get(job["report"]["html"])
        assert html.headers["content-type"] == "text/html; charset=utf-8"
        assert html.headers["content-disposition"].startswith("inline")
        assert (
            "frame-ancestors 'self' https://example.test" in html.headers["content-security-policy"]
        )
        assert "KV &lt;script&gt;" in html.text and "<script>" not in html.text
        assert "2026-10-19 至 2026-11-17" in html.text
        assert html.text.index("<h2>PR 进展") < html.text.index("<h2>相关论文")
        assert html.text.index('<section id="gaps">') < html.text.index("<h2>检索与综合方法")
        assert "研究类型：快速调研" in html.text
        assert "综合方法：摘要和 PR 描述" in html.text
        assert "报告生成记录" not in html.text
        structured = client.get(job["report"]["json"]).json()
        assert structured["methodology"]["searchDate"] == "2026-11-17"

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
            jobs = [client.post(JOBS_PATH, json={"query": f"KV {i}"}) for i in range(4)]
            assert all(response.status_code == 202 for response in jobs)
            full = client.post(JOBS_PATH, json={"query": "KV extra"})
            assert full.status_code == 429 and full.headers["retry-after"] == "30"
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
        assert "html" in job["report"] and "pdf" not in job["report"]
        assert client.get(path + "/report.pdf").status_code == 404

        failed = client.post(JOBS_PATH, json={"query": "failure"})
        job = await_job(client, failed.headers["location"])
        assert job["status"] == "failed"
        assert "report" not in job
        assert "private" not in job["error"]


def test_completed_artifacts_and_history_survive_restart_and_delete(tmp_path):
    directory = tmp_path / "persistent"
    with TestClient(create_app(query_report, data_dir=directory)) as client:
        submitted = client.post(JOBS_PATH, json={"query": "KV cache"})
        path = submitted.headers["location"]
        job = await_job(client, path)
        original = client.get(job["report"]["json"]).json()
        assert original["query"] == "KV cache"
        assert job["createdAt"].endswith("Z") and job["finishedAt"].endswith("Z")

    def should_not_run(*args, **kwargs):
        pytest.fail("completed report was regenerated")

    with TestClient(create_app(should_not_run, data_dir=directory)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.get(path).json()["status"] == "complete"
        assert client.get(path + "/report.json").json() == original
        history = client.get(JOBS_PATH + "?limit=1&offset=0").json()
        assert [row["id"] for row in history["jobs"]] == [job["id"]]
        assert client.get(JOBS_PATH + "?limit=101").status_code == 422
        assert client.get(JOBS_PATH + "?offset=10001").status_code == 422
        assert client.delete(path).status_code == 204
        assert client.get(path).status_code == 404
        assert client.get(path + "/report.html").status_code == 404


def test_restart_resumes_queued_jobs_and_marks_running_job_interrupted(tmp_path):
    directory = tmp_path / "persistent"
    store = ResearchStore(directory)
    interrupted, _ = store.enqueue("already running", 30, fingerprint="running")
    store.claim_next()
    queued, _ = store.enqueue("still queued", 30, fingerprint="queued")
    calls = []

    def observed_query(query, **kwargs):
        calls.append(query)
        return query_report(query, **kwargs)

    with TestClient(create_app(observed_query, data_dir=directory)) as client:
        recovered = client.get(f"{JOBS_PATH}/{interrupted['id']}").json()
        assert recovered["status"] == "failed"
        assert recovered["errorCode"] == "interrupted" and recovered["retryable"] is True
        assert await_job(client, f"{JOBS_PATH}/{queued['id']}")["status"] == "complete"
        assert calls == ["still queued"]


def test_idempotency_cache_refresh_and_conflict_survive_restart(tmp_path):
    directory = tmp_path / "persistent"
    calls = []

    def observed_query(query, **kwargs):
        calls.append(query)
        return generated_report(query, **kwargs)

    with TestClient(create_app(observed_query, data_dir=directory)) as client:
        first = client.post(
            JOBS_PATH, json={"query": "KV cache"}, headers={"Idempotency-Key": "repeat-request"}
        )
        first_job = await_job(client, first.headers["location"])
        hit = client.post(JOBS_PATH, json={"query": "KV cache"}).json()
        assert hit["id"] == first_job["id"] and hit["cached"] is True
        assert hit["generatedAt"] == first_job["generatedAt"]
        assert (
            client.post(
                JOBS_PATH,
                json={"query": "other query"},
                headers={"Idempotency-Key": "repeat-request"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                JOBS_PATH, json={"query": "KV cache"}, headers={"Idempotency-Key": "x" * 129}
            ).status_code
            == 422
        )
        refreshed = client.post(JOBS_PATH, json={"query": "KV cache", "force_refresh": True})
        assert refreshed.json()["id"] != first_job["id"]
        await_job(client, refreshed.headers["location"])

    with TestClient(create_app(observed_query, data_dir=directory)) as client:
        same = client.post(
            JOBS_PATH, json={"query": "KV cache"}, headers={"Idempotency-Key": "repeat-request"}
        )
        assert same.json()["id"] == first_job["id"]
        assert len(calls) == 2


def test_active_jobs_are_deduplicated_and_cannot_be_deleted():
    started, release = Event(), Event()

    def waiting_query(query, **kwargs):
        started.set()
        release.wait(5)
        return query_report(query, **kwargs)

    with TestClient(create_app(waiting_query)) as client:
        try:
            first = client.post(JOBS_PATH, json={"query": "KV cache"})
            assert started.wait(3)
            duplicate = client.post(JOBS_PATH, json={"query": "KV cache"})
            assert duplicate.json()["id"] == first.json()["id"]
            assert client.delete(first.headers["location"]).status_code == 409
        finally:
            release.set()


def test_single_instance_lock_and_static_website(tmp_path):
    directory = tmp_path / "persistent"
    website = tmp_path / "site"
    website.mkdir()
    (website / "index.html").write_text("<h1>Research</h1>", encoding="utf-8")
    with TestClient(create_app(query_report, data_dir=directory, web_dir=website)) as client:
        assert "Research" in client.get("/").text
        assert client.get("/api/missing").status_code == 404
        assert client.get("/api/missing").headers["content-type"].startswith("application/json")
        assert client.get("/readyz").status_code == 200
        with pytest.raises(RuntimeError, match="already in use"):
            with TestClient(create_app(query_report, data_dir=directory)):
                pass
    with TestClient(create_app(query_report, data_dir=directory)) as client:
        assert client.get("/readyz").status_code == 200


def test_hourly_limit_persists_after_report_deletion(monkeypatch, tmp_path):
    import sage_vllm_daily.topics.api as api

    monkeypatch.setattr(
        api, "ResearchStore", lambda directory: ResearchStore(directory, max_hourly=1)
    )
    with TestClient(create_app(query_report)) as client:
        created = client.post(JOBS_PATH, json={"query": "first"})
        await_job(client, created.headers["location"])
        assert client.delete(created.headers["location"]).status_code == 204
        limited = client.post(JOBS_PATH, json={"query": "second"})
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["retry-after"]) <= 3601


def test_shutdown_finishes_current_job_and_preserves_waiting_jobs(tmp_path):
    directory = tmp_path / "persistent"
    started, release = Event(), Event()
    calls = []

    def waiting_query(query, **kwargs):
        calls.append(query)
        started.set()
        release.wait(5)
        return query_report(query, **kwargs)

    with TestClient(create_app(waiting_query, data_dir=directory)) as client:
        try:
            first = client.post(JOBS_PATH, json={"query": "first"})
            assert started.wait(3)
            queued = client.post(JOBS_PATH, json={"query": "second"})
            worker = client.app.state.research_worker
            worker.stopping.set()
            worker.wake.set()
            assert client.get("/readyz").status_code == 503
        finally:
            release.set()
    assert calls == ["first"]
    store = ResearchStore(directory)
    assert store.get(first.json()["id"])["status"] == "complete"
    assert store.get(queued.json()["id"])["status"] == "queued"
    with TestClient(create_app(query_report, data_dir=directory)) as client:
        assert await_job(client, queued.headers["location"])["status"] == "complete"


def test_queued_job_with_changed_model_requires_explicit_resubmission(monkeypatch, tmp_path):
    import sage_vllm_daily.topics.api as api

    directory = tmp_path / "persistent"
    store = ResearchStore(directory)
    queued, _ = store.enqueue(
        "KV cache", 30, fingerprint="original-model", model={"model": "model-x"}
    )
    monkeypatch.setattr(api, "_model_identity", lambda: {"model": "model-y"})
    calls = []

    def observed_query(query, **kwargs):
        calls.append(query)
        return query_report(query, **kwargs)

    path = f"{JOBS_PATH}/{queued['id']}"
    with TestClient(create_app(observed_query, data_dir=directory)) as client:
        failed = await_job(client, path)
        assert failed["status"] == "failed"
        assert failed["errorCode"] == "configuration_changed"
        assert failed["retryable"] is True and "stage" not in failed
        assert calls == []
    with TestClient(create_app(observed_query, data_dir=directory)) as client:
        assert client.get(path).json()["errorCode"] == "configuration_changed"
        assert calls == []
