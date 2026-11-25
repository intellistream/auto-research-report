"""Exercise HTTP job state and report delivery without calling upstream services."""

import ast
import inspect
import json
import runpy
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from sage_vllm_daily.config import ResearchModelRouting
from sage_vllm_daily.topics import api
from sage_vllm_daily.topics.api import JOBS_PATH, create_app
from sage_vllm_daily.topics.storage import ResearchStore, request_fingerprint

V2_ROUTING_SETTINGS = {
    "RESEARCH_FAST_MODEL": "fast-override",
    "RESEARCH_READER_MODEL": "reader-override",
    "RESEARCH_WRITER_MODEL": "writer-override",
    "RESEARCH_REVIEW_MODEL": "review-override",
    "RESEARCH_FAST_REASONING_EFFORT": "high",
    "RESEARCH_READER_REASONING_EFFORT": "high",
    "RESEARCH_WRITER_REASONING_EFFORT": "high",
    "RESEARCH_REVIEW_REASONING_EFFORT": "high",
    "RESEARCH_WRITER_FALLBACK_MODEL": "fallback-override",
    "RESEARCH_WRITER_MAX_TOKENS": "12288",
    "RESEARCH_DAILY_CORPUS_DIR": "/fixture/corpus",
}

V2_PROMPTS = (
    "V2_WRITER_PROMPT",
    "V2_POLISH_PROMPT",
    "V2_REVISION_PROMPT",
    "V2_SYNTHESIS_REVIEW_PROMPT",
    "RESEARCH_PLAN_PROMPT",
    "TRIAGE_PROMPT",
    "CARD_V2_PROMPT",
    "PR_CARD_PROMPT_V2",
)


@pytest.fixture(autouse=True)
def isolated_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path / "research"))
    monkeypatch.delenv("RESEARCH_WEB_DIR", raising=False)


@pytest.fixture
def isolated_model_routing(monkeypatch):
    for key in (
        *V2_ROUTING_SETTINGS,
        "RESEARCH_MODEL_BACKEND",
        "RESEARCH_MODEL",
        "SAGE_DAILY_BACKEND",
        "SAGE_DAILY_MODEL",
        "SAGE_DAILY_BASE_URL",
        "SAGE_DAILY_MODEL_PROXY",
        "LONGCAT_THINKING",
        "LONGCAT_NATIVE_TOOLS",
    ):
        monkeypatch.delenv(key, raising=False)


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
        assert "检索与综合方法" not in html.text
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


@pytest.mark.parametrize("backend", [None, "opencode-go", "longcat"])
def test_model_identity_uses_resolved_v2_routing(monkeypatch, isolated_model_routing, backend):
    if backend is not None:
        monkeypatch.setenv("RESEARCH_MODEL_BACKEND", backend)
    selected = backend or "opencode-go"
    routing = ResearchModelRouting.from_env(selected)
    identity = api._model_identity()
    assert identity == {
        "backend": selected,
        "model": routing.writer.model,
        "reviewModel": routing.review.model,
        "baseUrl": routing.writer.resolved_base_url,
        "thinking": routing.writer.thinking,
        "routing": routing.identity(),
    }
    if selected == "opencode-go":
        assert [
            identity["routing"][tier]["model"] for tier in ("fast", "reader", "writer", "review")
        ] == [
            "glm-5.3-flash",
            "glm-5.3",
            "glm-5.3",
            "glm-5.3-flash",
        ]
        assert identity["model"] == "glm-5.3"
        assert identity["reviewModel"] == "glm-5.3-flash"
        assert identity["baseUrl"] == "https://opencode.ai/inference/go/openai/v1"


@pytest.mark.parametrize("key,value", V2_ROUTING_SETTINGS.items())
def test_routing_changes_invalidate_cache_and_queued_jobs(
    monkeypatch, tmp_path, isolated_model_routing, key, value
):
    directory = tmp_path / "persistent"
    calls = []

    def observed_query(query, **kwargs):
        calls.append(query)
        return generated_report(query, **kwargs)

    def pdf_renderer(report, path):
        path.write_bytes(b"%PDF-routing-fixture")

    original = api._model_identity()
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    original_fingerprint = request_fingerprint(
        "KV cache", 30, model=original, cache_version=api.CACHE_VERSION, now=now
    )
    with TestClient(create_app(observed_query, pdf_renderer, data_dir=directory)) as client:
        first = client.post(JOBS_PATH, json={"query": "KV cache"})
        assert first.status_code == 202
        first_job = await_job(client, first.headers["location"])
        assert first_job["status"] == "complete"
        hit = client.post(JOBS_PATH, json={"query": "KV cache"}).json()
        assert hit["id"] == first_job["id"] and hit["cached"] is True

    store = ResearchStore(directory)
    queued, reused = store.enqueue(
        "queued query",
        30,
        fingerprint=request_fingerprint(
            "queued query", 30, model=original, cache_version=api.CACHE_VERSION
        ),
        model=original,
        cache_version=api.CACHE_VERSION,
    )
    assert not reused and queued["status"] == "queued"
    monkeypatch.setenv(key, f" {value} ")
    changed = api._model_identity()
    assert changed != original
    assert changed["routing"] == ResearchModelRouting.from_env("opencode-go").identity()
    assert changed["v2Routing"] == {key: value}
    if key == "RESEARCH_WRITER_MAX_TOKENS":
        assert changed["routing"]["writer"]["max_tokens"] == int(value)
        assert (
            changed["routing"]["writer"]["max_tokens"]
            != original["routing"]["writer"]["max_tokens"]
        )
    assert original_fingerprint != request_fingerprint(
        "KV cache", 30, model=changed, cache_version=api.CACHE_VERSION, now=now
    )
    with TestClient(create_app(observed_query, pdf_renderer, data_dir=directory)) as client:
        failed = await_job(client, f"{JOBS_PATH}/{queued['id']}")
        assert failed["status"] == "failed"
        assert failed["errorCode"] == "configuration_changed"
        assert failed["retryable"] is True and "stage" not in failed
        assert calls == ["KV cache"]
        miss = client.post(JOBS_PATH, json={"query": "KV cache"})
        assert miss.status_code == 202
        assert miss.json()["id"] != first_job["id"] and miss.json()["cached"] is False
        replacement = await_job(client, miss.headers["location"])
        assert replacement["status"] == "complete"
        hit = client.post(JOBS_PATH, json={"query": "KV cache"}).json()
        assert hit["id"] == replacement["id"] and hit["cached"] is True
        assert calls == ["KV cache", "KV cache"]


def test_model_identity_snapshots_all_explicit_v2_settings(monkeypatch, isolated_model_routing):
    for key, value in V2_ROUTING_SETTINGS.items():
        monkeypatch.setenv(key, f" {value} ")
    identity = api._model_identity()
    assert identity["v2Routing"] == V2_ROUTING_SETTINGS
    assert identity["routing"] == ResearchModelRouting.from_env("opencode-go").identity()
    assert identity["routing"]["writer"]["max_tokens"] == int(
        identity["v2Routing"]["RESEARCH_WRITER_MAX_TOKENS"]
    )
    assert identity["model"] == V2_ROUTING_SETTINGS["RESEARCH_WRITER_MODEL"]
    assert identity["reviewModel"] == V2_ROUTING_SETTINGS["RESEARCH_REVIEW_MODEL"]


def test_model_identity_omits_empty_explicit_values(monkeypatch, isolated_model_routing):
    monkeypatch.setenv("RESEARCH_DAILY_CORPUS_DIR", " ")
    monkeypatch.setenv("RESEARCH_WRITER_FALLBACK_MODEL", " ")
    identity = api._model_identity()
    assert "v2Routing" not in identity
    assert identity["routing"]["writer"]["fallback_model"] is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("RESEARCH_MODEL_BACKEND", "unsupported"),
        ("RESEARCH_FAST_REASONING_EFFORT", "invalid"),
        ("RESEARCH_WRITER_FALLBACK_MODEL", "bad model"),
    ],
)
def test_invalid_model_routing_keeps_graceful_identity(
    monkeypatch, isolated_model_routing, key, value
):
    monkeypatch.setenv("SAGE_DAILY_MODEL", "daily-only-model")
    monkeypatch.setenv(key, value)
    identity = api._model_identity()
    assert identity["backend"] == (value if key == "RESEARCH_MODEL_BACKEND" else "opencode-go")
    assert identity["model"] == "daily-only-model" and identity["invalid"] is True
    assert "routing" not in identity
    if key in V2_ROUTING_SETTINGS:
        assert identity["v2Routing"] == {key: value}


@pytest.mark.parametrize("unknown", [False, True])
def test_server_config_accepts_v2_settings_and_legacy_keys(tmp_path, monkeypatch, unknown):
    server_path = Path(__file__).resolve().parents[1] / "scripts" / "run_research_server.py"
    server = runpy.run_path(str(server_path))
    legacy = {
        "RESEARCH_DATA_DIR",
        "RESEARCH_WEB_DIR",
        "RESEARCH_MODEL_BACKEND",
        "RESEARCH_MODEL",
        "RESEARCH_ALLOWED_ORIGINS",
        "RESEARCH_PUBLIC_MODE",
        "TOPIC_PDF_FONT",
        "OPENCODE_GO_API_KEY",
        "LONGCAT_API_KEY",
        "GITHUB_TOKEN",
    }
    assert legacy | V2_ROUTING_SETTINGS.keys() <= server["CONFIG_KEYS"]
    assert {
        "RESEARCH_AGENT_API_KEYS",
        "RESEARCH_AGENT_MAX_ACTIVE",
        "RESEARCH_AGENT_MAX_HOURLY",
        "RESEARCH_MAX_DYNAMIC_SECONDS",
        "RESEARCH_WEBHOOK_TIMEOUT_SECONDS",
        "RESEARCH_FAST_CONCURRENCY",
        "RESEARCH_READER_CONCURRENCY",
        "RESEARCH_WRITER_CONCURRENCY",
        "RESEARCH_MAX_INFLIGHT",
        "OPENALEX_API_KEY",
    } <= server["CONFIG_KEYS"]
    config = dict.fromkeys(legacy, "fixture-value") | V2_ROUTING_SETTINGS
    config.update(
        RESEARCH_DATA_DIR=str(tmp_path),
        RESEARCH_MODEL_BACKEND="opencode-go",
        OPENCODE_GO_API_KEY="fixture-only",
    )
    if unknown:
        config["RESEARCH_UNKNOWN_SETTING"] = "reject-me"
    path = tmp_path / "server.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    calls = []
    environment = {"PATH": "fixture-path", "UNRELATED_SETTING": "discard-me"}
    fake_os = SimpleNamespace(
        name="nt",
        environ=environment,
        umask=lambda value: None,
        execv=lambda executable, arguments: calls.append((executable, arguments)),
    )
    monkeypatch.setitem(server["main"].__globals__, "os", fake_os)
    monkeypatch.setitem(
        server["main"].__globals__, "sys", SimpleNamespace(executable="python", platform="win32")
    )
    monkeypatch.setattr("sys.argv", [str(server_path), "--config", str(path)])
    if unknown:
        with pytest.raises(SystemExit) as error:
            server["main"]()
        assert error.value.code == 2 and calls == []
        assert environment == {"PATH": "fixture-path", "UNRELATED_SETTING": "discard-me"}
    else:
        server["main"]()
        assert all(environment[key] == value for key, value in config.items())
        assert "UNRELATED_SETTING" not in environment
        assert len(calls) == 1 and "uvicorn" in calls[0][1]


@pytest.mark.parametrize("prompt_name", V2_PROMPTS)
def test_cache_version_covers_each_active_v2_prompt(monkeypatch, prompt_name):
    source = ast.parse(inspect.getsource(api))
    assignment = next(
        node
        for node in source.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "CACHE_VERSION" for target in node.targets
        )
    )
    assert isinstance(assignment.value, ast.Call)
    assert isinstance(assignment.value.func, ast.Name) and assignment.value.func.id == "digest"
    payload_node = assignment.value.args[0]
    assert isinstance(payload_node, ast.Dict)
    assert set(V2_PROMPTS) <= {
        value.id for value in payload_node.values if isinstance(value, ast.Name)
    }
    expression = compile(ast.Expression(payload_node), "<cache-prompts>", "eval")
    payload = eval(expression, vars(api))
    assert payload["version"] == api.AGENT_VERSION
    assert payload["reportSchemaVersion"] == api.REPORT_SCHEMA_VERSION
    assert payload["reportContractRevision"] == api.REPORT_CONTRACT_REVISION == 3
    assert api.digest(payload) == api.CACHE_VERSION
    monkeypatch.setattr(api, prompt_name, getattr(api, prompt_name) + "\nPrompt revision fixture.")
    changed_version = api.digest(eval(expression, vars(api)))
    assert changed_version != api.CACHE_VERSION
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    assert request_fingerprint(
        "KV cache", 30, cache_version=api.CACHE_VERSION, now=now
    ) != request_fingerprint("KV cache", 30, cache_version=changed_version, now=now)


def test_cache_version_changes_when_report_contract_revision_is_bumped(monkeypatch):
    assignment = next(
        node
        for node in ast.parse(inspect.getsource(api)).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "CACHE_VERSION" for target in node.targets
        )
    )
    expression = compile(ast.Expression(assignment.value), "<cache-contract-revision>", "eval")
    assert api.REPORT_CONTRACT_REVISION == 3
    assert eval(expression, vars(api)) == api.CACHE_VERSION
    monkeypatch.setattr(api, "REPORT_CONTRACT_REVISION", 4)
    changed_version = eval(expression, vars(api))
    assert changed_version != api.CACHE_VERSION
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    assert request_fingerprint(
        "KV cache", 30, cache_version=api.CACHE_VERSION, now=now
    ) != request_fingerprint("KV cache", 30, cache_version=changed_version, now=now)


@pytest.mark.parametrize("length", [200, 512])
def test_internal_api_accepts_long_utf8_compound_queries(length):
    query = ("如何优化混合推理解码等待并降低批次开销同时评估昇腾平台适用性？" * 20)[:length]
    body = json.dumps({"query": query}, ensure_ascii=False).encode("utf-8")
    assert len(query) == length and len(body) <= 2048

    def pdf_renderer(report, path):
        path.write_bytes(b"%PDF-long-query-fixture")

    with TestClient(create_app(query_report, pdf_renderer)) as client:
        submitted = client.post(
            JOBS_PATH, content=body, headers={"Content-Type": "application/json"}
        )
        assert submitted.status_code == 202
        job = await_job(client, submitted.headers["location"])
        assert job["status"] == "complete" and job["query"] == query
        structured = client.get(job["report"]["json"])
        assert structured.status_code == 200 and structured.json()["query"] == query


def test_internal_api_rejects_513_chars_and_preserves_body_byte_limit():
    query = "研究" * 256 + "问"
    body = json.dumps({"query": query}, ensure_ascii=False).encode("utf-8")
    assert len(query) == 513 and len(body) < 2048
    with TestClient(create_app(query_report)) as client:
        rejected = client.post(
            JOBS_PATH, content=body, headers={"Content-Type": "application/json"}
        )
        assert rejected.status_code == 422 and "2–512" in rejected.json()["detail"]
        valid = json.dumps({"query": "研究" * 256}, ensure_ascii=False).encode("utf-8")
        oversized = valid + b" " * (2049 - len(valid))
        assert len(oversized) == 2049
        assert (
            client.post(
                JOBS_PATH, content=oversized, headers={"Content-Type": "application/json"}
            ).status_code
            == 413
        )
        assert api.MAX_REQUEST_BYTES == 2048
        assert client.app.state.research_store.list_jobs() == []
