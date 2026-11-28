"""Controlled identities and generation; real HTTP, SQLite and existing worker."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from sage_vllm_daily.topics.jobs import ResearchWorker
from sage_vllm_daily.workbench.research import (
    ResearchConfig,
    ResearchError,
    ResearchService,
    ResearchStore,
)

SECRET = "PRIVATE_RESEARCH_BODY_78291"


@dataclass
class Environment:
    store: ResearchStore
    clock: list
    path: Path
    keys: object

    def member(self, owner, **changes):
        with sqlite3.connect(self.path) as conn:
            for key, value in changes.items():
                assert key in {"status", "daily_generation_limit", "active_job_limit", "is_admin"}
                conn.execute(f"UPDATE test_members SET {key}=? WHERE user_id=?", (value, owner))

    def study(self, owner="A", name=None):
        return self.store.create_study(
            owner, name or SECRET, idempotency_key=f"study-{next(self.keys)}"
        )[0]

    def job(self, study, owner="A", query=None, **options):
        return self.store.enqueue(
            owner, study["id"], query or SECRET, idempotency_key=f"job-{next(self.keys)}", **options
        )[0]

    def finish(self, job=None, content="first", pdf=b"%PDF-first"):
        claimed = self.store.claim_next()
        assert claimed is not None
        if job:
            assert claimed["id"] == job["id"]
        self.store.progress(claimed["id"], "searching")
        self.store.complete(claimed["id"], fixture_report(content), f"<p>{content}</p>", pdf)
        return claimed


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE test_members (
        user_id TEXT PRIMARY KEY,status TEXT,is_admin INTEGER,daily_generation_limit INTEGER,active_job_limit INTEGER)""")
        conn.executemany(
            "INSERT INTO test_members VALUES (?,'active',?,50,10)", [("A", 0), ("B", 0), ("M", 1)]
        )

    def resolver(owner, *, connection):
        row = connection.execute("SELECT * FROM test_members WHERE user_id=?", (owner,)).fetchone()
        if row is None or row["status"] != "active":
            raise ValueError("Unavailable member")
        return SimpleNamespace(**{**dict(row), "is_admin": bool(row["is_admin"])})

    clock = [1_795_839_000.0]
    store = ResearchStore(
        path,
        member_resolver=resolver,
        config=ResearchConfig(report_retention_seconds=100, study_retention_seconds=200),
        clock=lambda: clock[0],
    )
    return Environment(store, clock, path, count())


def fixture_report(content):
    return {
        "query": content,
        "title": content,
        "abstract": "受控报告",
        "asOf": "2026-11-28",
        "version": content,
        "revision": 1,
        "publication": {"notice": "测试"},
        "methodology": {
            "type": "受控",
            "searchDate": "2026-11-28",
            "scope": "test",
            "searchStrategy": "fixture",
            "synthesis": "fixture",
            "inclusionCriteria": [],
            "exclusionCriteria": [],
        },
        "coverage": {
            "startDate": "2026-10-29",
            "endDate": "2026-11-28",
            "searchTerms": [],
            "sources": [],
        },
        "synthesisStatus": "insufficient_evidence",
        "review": {"status": "needs_revision"},
        "papers": [],
        "pullRequests": [],
        "references": [],
        "sections": [],
        "researchQuestions": [],
        "taxonomy": [],
        "gaps": [],
        "limitations": [],
    }


def assert_error(code, call):
    with pytest.raises(ResearchError) as caught:
        call()
    assert caught.value.code == code


def test_empty_study_persists_without_generation_charge_and_list_is_owned(env):
    a = env.study()
    env.study("B")
    reopened = ResearchStore(
        env.path,
        member_resolver=env.store.member_resolver,
        config=env.store.config,
        clock=lambda: env.clock[0],
    )
    assert reopened.list_studies("A")["total"] == 1
    assert reopened.get_study("A", a["id"])["reportCount"] == 0
    assert reopened.usage("A")["charged"] == 0
    assert_error("not_found", lambda: reopened.get_study("B", a["id"]))
    assert_error("not_found", lambda: reopened.get_study("M", a["id"]))


def test_multireport_retry_never_overwrites_and_parent_name_does_not_change_context(env):
    study = env.study()
    first = env.job(study, query="first research")
    env.finish(first, "first")
    second = env.job(study, query="second research")
    env.finish(second, "second", pdf=None)
    failed = env.job(study, query="third research")
    env.store.claim_next()
    env.store.progress(failed["id"], "searching")
    env.store.fail(failed["id"], SECRET, code="generation_failed", retryable=True)
    retry, reused = env.store.retry("A", study["id"], failed["id"], idempotency_key="retry-third")
    assert not reused and retry["retryOf"] == failed["id"] and retry["studyId"] == study["id"]
    env.finish(retry, "third")
    env.store.update_study("A", study["id"], name="renamed")
    assert env.store.get_study("A", study["id"])["reportCount"] == 3
    assert env.store.list_studies("A")["total"] == 1
    assert env.store.artifacts("A", study["id"], first["id"])[1] == "<p>first</p>"
    assert env.store.artifacts("A", study["id"], second["id"])[1:] == ("<p>second</p>", None)
    rows = env.store.list_jobs("A", study["id"])["jobs"]
    assert [r["number"] for r in rows] == [4, 3, 2, 1]
    assert rows[1]["status"] == "failed"
    assert rows[-1]["query"] == "first research"
    assert rows[0]["synthesisStatus"] == "insufficient_evidence"
    assert rows[0]["reviewStatus"] == "needs_revision"


def test_same_query_new_success_and_no_cross_study_or_account_reuse(env):
    a1, a2, b = env.study(), env.study(), env.study("B")
    first = env.job(a1)
    other = env.job(a2)
    foreign = env.job(b, "B")
    assert len({first["id"], other["id"], foreign["id"]}) == 3
    env.finish(first)
    again = env.job(a1)
    assert again["id"] != first["id"]
    for owner, study_id in [("A", a2["id"]), ("B", b["id"]), ("M", a1["id"])]:
        assert_error("not_found", lambda: env.store.get_job(owner, study_id, first["id"]))
        assert_error("not_found", lambda: env.store.artifacts(owner, study_id, first["id"]))
        assert_error("not_found", lambda: env.store.delete_job(owner, study_id, first["id"]))
        assert_error(
            "not_found",
            lambda: env.store.retry(owner, study_id, first["id"], idempotency_key="invalid-retry"),
        )


def test_atomic_idempotency_and_inflight_scope(env):
    study, other = env.study(), env.study()
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(
                lambda _: env.store.enqueue("A", study["id"], SECRET, idempotency_key="same"),
                range(8),
            )
        )
    ids = {job["id"] for job, reused in results}
    assert len(ids) == 1 and sum(not reused for job, reused in results) == 1
    merged, reused = env.store.enqueue("A", study["id"], SECRET, idempotency_key="another")
    assert reused and merged["id"] in ids
    assert env.store.usage("A")["charged"] == 1
    assert_error(
        "idempotency_conflict",
        lambda: env.store.enqueue("A", other["id"], SECRET, idempotency_key="same"),
    )
    assert_error(
        "idempotency_conflict",
        lambda: env.store.enqueue("A", study["id"], "changed", idempotency_key="same"),
    )
    env.finish()
    replay, reused = env.store.enqueue(
        "A", study["id"], SECRET, idempotency_key="another", ready=False
    )
    assert reused and replay["id"] == merged["id"]
    assert env.store.usage("A")["charged"] == 1
    b = env.study("B")
    own, reused = env.store.enqueue("B", b["id"], SECRET, idempotency_key="same")
    assert not reused and own["id"] != merged["id"]


@pytest.mark.parametrize("daily,active,expected", [(3, 50, 3), (50, 2, 2)])
def test_quota_competition_is_atomic_across_all_studies(env, daily, active, expected):
    env.member("A", daily_generation_limit=daily, active_job_limit=active)
    studies = [env.study() for _ in range(8)]

    def attempt(item):
        i, study = item
        try:
            return env.store.enqueue(
                "A", study["id"], f"question {i}", idempotency_key=f"race-{i}"
            )[0]
        except ResearchError as exc:
            assert exc.code in {"daily_limit", "active_limit"}
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        jobs = list(executor.map(attempt, enumerate(studies)))
    assert sum(job is not None for job in jobs) == expected
    assert env.store.usage("A")["charged"] == expected
    assert env.store.usage("A")["accepted"] == expected


def test_edited_policy_is_reread_and_daily_boundary_is_beijing(env):
    study = env.study()
    env.member("A", daily_generation_limit=0)
    assert_error("daily_limit", lambda: env.job(study))
    assert env.store.usage("A")["accepted"] == 0
    assert env.store.list_studies("A")["total"] == 1
    env.member("A", daily_generation_limit=1)
    job = env.job(study)
    env.finish(job)
    env.clock[0] += 86400
    assert env.store.usage("A")["charged"] == 0
    assert env.store.usage("A")["resetsAt"].endswith("16:00:00Z")


def test_no_charge_on_capacity_not_ready_and_refund_once_before_work(env):
    study = env.study()
    assert_error("not_ready", lambda: env.job(study, ready=False))
    assert env.store.usage("A")["accepted"] == 0
    first = env.job(study)
    env.store.fail(first["id"], SECRET, code="configuration_changed", retryable=True)
    env.store.fail(first["id"], SECRET, code="configuration_changed", retryable=True)
    assert env.store.usage("A")["refunded"] == 1
    second = env.job(study)
    env.store.claim_next()
    env.store.progress(second["id"], "searching")
    env.store.fail(second["id"], SECRET, code="generation_failed", retryable=True)
    env.store.fail(second["id"], SECRET)
    assert env.store.usage("A")["charged"] == 1
    assert env.store.usage("A")["accepted"] == 2
    assert env.store.usage("A")["refunded"] == 1


def test_delete_one_vs_all_preserves_usage_and_confirmation_tombstones(env):
    study, created = env.store.create_study("A", SECRET, idempotency_key="create-once")
    first, _ = env.store.enqueue("A", study["id"], "first", idempotency_key="first-once")
    env.finish(first)
    second = env.job(study, query="second")
    assert_error("active_jobs", lambda: env.store.delete_study("A", study["id"]))
    assert_error("active_jobs", lambda: env.store.delete_job("A", study["id"], second["id"]))
    env.finish(second)
    env.store.delete_job("A", study["id"], first["id"])
    assert env.store.get_study("A", study["id"])["reportCount"] == 1
    assert env.store.usage("A")["charged"] == 2
    assert_error(
        "content_gone",
        lambda: env.store.enqueue("A", study["id"], "first", idempotency_key="first-once"),
    )
    env.store.delete_study("A", study["id"])
    assert_error(
        "content_gone", lambda: env.store.create_study("A", SECRET, idempotency_key="create-once")
    )
    assert env.store.list_studies("A")["total"] == 0
    assert env.store.usage("A")["charged"] == 2
    assert SECRET not in env.store.journal.read_text()


def test_retention_clears_one_body_but_keeps_generation_history(env):
    study = env.study()
    first = env.job(study, query="old")
    env.finish(first)
    env.clock[0] += 10
    second = env.job(study, query="new")
    env.finish(second)
    env.clock[0] += 91
    assert_error("report_expired", lambda: env.store.artifacts("A", study["id"], first["id"]))
    assert env.store.artifacts("A", study["id"], second["id"])[1] == "<p>first</p>"
    assert env.store.get_study("A", study["id"])["reportCount"] == 1
    env.store.prune()
    assert env.store.get_job("A", study["id"], first["id"])["reportExpired"]
    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT report_json,html,pdf FROM wb_research_jobs WHERE id=?", (first["id"],)
        ).fetchone() == (None, None, None)
    env.clock[0] += 200
    env.store.prune()
    assert_error("not_found", lambda: env.store.get_study("A", study["id"]))


def test_study_cannot_expire_before_active_job_or_promised_report(env):
    env.store.config = ResearchConfig(report_retention_seconds=100, study_retention_seconds=5)
    study = env.study()
    job = env.job(study)
    env.clock[0] += 10
    env.store.prune()
    assert env.store.list_studies("A")["total"] == 1
    env.finish(job)
    env.clock[0] += 6
    env.store.prune()
    assert env.store.get_study("A", study["id"])["reportCount"] == 1
    env.clock[0] += 95
    env.store.prune()
    assert_error("not_found", lambda: env.store.get_study("A", study["id"]))


def test_restore_replays_newer_deletions_and_expiration_without_body_resurrection(env, tmp_path):
    study = env.study()
    first = env.job(study, query="first")
    env.finish(first, SECRET)
    second = env.job(study, query="second")
    env.finish(second, SECRET)
    backup = tmp_path / "older.sqlite3"
    with sqlite3.connect(env.path) as src, sqlite3.connect(backup) as dest:
        src.backup(dest)
    env.store.delete_job("A", study["id"], first["id"])
    env.clock[0] += 101
    env.store.prune()
    restored = ResearchStore(
        backup,
        member_resolver=env.store.member_resolver,
        config=ResearchConfig(
            report_retention_seconds=100,
            study_retention_seconds=200,
            deletion_journal=env.store.journal,
        ),
        clock=lambda: env.clock[0],
    )
    assert_error("not_found", lambda: restored.get_job("A", study["id"], first["id"]))
    assert_error("report_expired", lambda: restored.artifacts("A", study["id"], second["id"]))
    with sqlite3.connect(backup) as conn:
        assert SECRET not in str(
            conn.execute("SELECT report_json,html,pdf FROM wb_research_jobs").fetchall()
        )
    env.store.delete_study("A", study["id"])
    restored.replay_deletions()
    assert restored.list_studies("A")["total"] == 0


def test_restart_preserves_queue_and_reports_and_marks_only_running_interrupted(env):
    study = env.study()
    first = env.job(study, query="complete")
    env.finish(first)
    running = env.job(study, query="running")
    env.store.claim_next()
    env.store.progress(running["id"], "searching")
    queued = env.job(study, query="queued")
    restarted = ResearchStore(
        env.path,
        member_resolver=env.store.member_resolver,
        config=env.store.config,
        clock=lambda: env.clock[0],
    )
    assert restarted.recover_interrupted() == 1
    assert restarted.recover_interrupted() == 0
    assert restarted.get_job("A", study["id"], running["id"])["errorCode"] == "interrupted"
    assert restarted.get_job("A", study["id"], queued["id"])["status"] == "queued"
    assert restarted.artifacts("A", study["id"], first["id"])[1] == "<p>first</p>"
    retry, _ = restarted.retry("A", study["id"], running["id"], idempotency_key="restart-retry")
    assert retry["studyId"] == study["id"]


def test_admin_projection_and_audit_are_content_free(env):
    study = env.study()
    job = env.job(study)
    env.store.claim_next()
    env.store.progress(job["id"], SECRET)
    queue = env.store.admin_queue("M")
    assert queue["jobs"][0]["stage"] == "processing"
    assert SECRET not in json.dumps(queue)
    assert SECRET not in json.dumps(env.store.admin_usage("M"))
    assert_error("admin_required", lambda: env.store.admin_queue("A"))
    assert_error("admin_required", lambda: env.store.admin_usage("A"))
    env.store.fail(job["id"], SECRET, code=SECRET, retryable=True)
    assert SECRET not in env.store.get_job("A", study["id"], job["id"])["error"]
    with sqlite3.connect(env.path) as conn:
        assert SECRET not in str(conn.execute("SELECT * FROM wb_research_audit").fetchall())
        assert SECRET not in str(conn.execute("SELECT * FROM wb_research_keys").fetchall())
        assert SECRET not in str(conn.execute("SELECT * FROM wb_research_usage").fetchall())


class ReadyWorker:
    def ready(self):
        return True

    def notify(self):
        pass


def controlled_api(env, *, worker=None):
    sessions = {"a1": "A", "a2": "A", "b": "B", "m": "M"}

    def member(request: Request):
        token = request.cookies.get("test-session")
        owner = sessions.get(token)
        if owner is None:
            raise HTTPException(401, {"code": "unauthenticated", "message": "请重新登录。"})
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.headers.get("x-csrf-token") != token
        ):
            raise HTTPException(403, {"code": "csrf_invalid", "message": "请求无效。"})
        return owner

    service = ResearchService(
        env.store, member_dependency=member, admin_dependency=member, worker=worker or ReadyWorker()
    )
    app = FastAPI()
    app.include_router(service.router)

    def client(token="a1"):
        return TestClient(app, cookies={"test-session": token}, headers={"X-CSRF-Token": token})

    return app, sessions, client


@pytest.mark.parametrize("fmt", ["html", "pdf", "json"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("download", ["0", "1"])
@pytest.mark.parametrize("token,status", [("b", 404), ("m", 404), ("unknown", 401)])
def test_all_direct_formats_require_identity_and_both_parent_and_owner(
    env, fmt, method, download, token, status
):
    study, wrong = env.study(), env.study()
    job = env.job(study)
    env.finish(job, SECRET)
    app, sessions, client = controlled_api(env)
    url = f"/api/research/studies/{study['id']}/jobs/{job['id']}/report.{fmt}?download={download}"
    with client(token) as http:
        result = http.request(method, url)
        assert result.status_code == status and SECRET not in result.text
        assert result.headers["cache-control"] == "no-store"
    with client() as http:
        assert http.request(method, url.replace(study["id"], wrong["id"])).status_code == 404
        result = http.request(method, url)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert ("attachment" if download == "1" else "inline") in result.headers[
            "content-disposition"
        ]


def test_http_crud_validation_and_missing_dependency_are_fail_closed(env):
    app = FastAPI()
    app.include_router(ResearchService(env.store, worker=ReadyWorker()).router)
    with TestClient(app) as http:
        assert http.get("/api/research/studies", headers={"X-User-Id": "A"}).status_code == 401
    app, sessions, client = controlled_api(env)
    with client() as http:
        base = "/api/research/studies"
        assert (
            http.post(
                base,
                json={"name": SECRET, "owner_user_id": "B"},
                headers={"Idempotency-Key": "spoof"},
            ).status_code
            == 422
        )
        assert http.post(base, json={"name": SECRET}).status_code == 422
        assert (
            http.post(
                base,
                content="x" * 8193,
                headers={"Content-Type": "application/json", "Idempotency-Key": "large"},
            ).status_code
            == 413
        )
        result = http.post(base, json={"name": SECRET}, headers={"Idempotency-Key": "create"})
        assert result.status_code == 201
        study = result.json()
        assert (
            http.post(base, json={"name": SECRET}, headers={"Idempotency-Key": "create"}).json()[
                "id"
            ]
            == study["id"]
        )
        path = f"{base}/{study['id']}"
        assert http.patch(path, json={"description": "updated"}).status_code == 200
        submitted = http.post(
            path + "/jobs",
            json={"query": "first", "days": 30},
            headers={"Idempotency-Key": "generate"},
        )
        assert submitted.status_code == 202 and submitted.json()["studyId"] == study["id"]
        assert http.delete(path).status_code == 409
        assert http.get(path + "/jobs").json()["total"] == 1
        env.finish(submitted.json(), SECRET, pdf=None)
        record = http.get(submitted.headers["location"]).json()
        assert "pdf" not in record["report"] and record["report"]["html"]
        assert http.get(record["report"]["html"].replace(".html", ".pdf")).status_code == 404
        assert http.get("/api/research/usage").json()["charged"] == 1
        assert http.delete(submitted.headers["location"]).status_code == 204
        assert http.delete(path).status_code == 204
        assert (
            http.post(
                base, json={"name": SECRET}, headers={"Idempotency-Key": "create"}
            ).status_code
            == 410
        )


def test_revoked_session_or_disabled_member_cannot_read_any_private_path(env):
    study = env.study()
    job = env.job(study)
    env.finish(job)
    app, sessions, client = controlled_api(env)
    urls = [
        "/api/research/studies",
        f"/api/research/studies/{study['id']}",
        f"/api/research/studies/{study['id']}/jobs/{job['id']}",
    ]
    urls += [url for url in env.store.get_job("A", study["id"], job["id"])["report"].values()]
    sessions.pop("a1")
    with client("a1") as http:
        assert all(http.get(url).status_code == 401 for url in urls)
    with client("a2") as http:
        assert all(http.get(url).status_code == 200 for url in urls)
        env.member("A", status="disabled")
        assert all(http.get(url).status_code == 403 for url in urls)
        assert (
            http.post(
                "/api/research/studies",
                json={"name": "disabled"},
                headers={"Idempotency-Key": "new"},
            ).status_code
            == 403
        )
    env.member("A", status="active")
    with client("a1") as http:
        assert http.get(urls[0]).status_code == 401


def test_existing_worker_survives_browser_close_and_log_exception_does_not_leak(env, caplog):
    study = env.study()
    job = env.job(study)
    started, release, done = Event(), Event(), Event()

    def query(text, *, days, progress):
        started.set()
        assert release.wait(3)
        progress("synthesizing")
        return fixture_report(SECRET)

    original = env.store.complete

    def completed(*args):
        original(*args)
        done.set()

    env.store.complete = completed
    worker = ResearchWorker(
        env.store, query, lambda report, path: path.write_bytes(b"%PDF-controlled")
    )
    app, sessions, client = controlled_api(env, worker=worker)
    worker.start()
    try:
        assert started.wait(3)
        with client("a1") as http:
            assert http.get("/api/research/studies").status_code == 200
        sessions.pop("a1")
        release.set()
        assert done.wait(3)
        with client("a2") as http:
            record = http.get(f"/api/research/studies/{study['id']}/jobs/{job['id']}").json()
            assert record["status"] == "complete"
            assert http.get(record["report"]["html"]).status_code == 200
    finally:
        release.set()
        worker.stop()
    assert SECRET not in caplog.text


def test_worker_stops_disabled_queued_and_running_at_stage_boundary(env, caplog):
    study = env.study()
    queued = env.job(study)
    env.member("A", status="disabled")
    assert env.store.claim_next() is None
    env.member("A", status="active")
    assert env.store.get_job("A", study["id"], queued["id"])["errorCode"] == "member_inactive"
    assert env.store.usage("A")["refunded"] == 1
    running = env.job(study)
    claimed = env.store.claim_next()

    def disabled_during_query(text, *, days, progress):
        env.member("A", status="disabled")
        progress("reviewing")
        pytest.fail("Disabled generation advanced past the boundary")

    ResearchWorker(
        env.store, disabled_during_query, lambda *args: pytest.fail("PDF should not render")
    )._process(claimed)
    env.member("A", status="active")
    state = env.store.get_job("A", study["id"], running["id"])
    assert state["status"] == "failed" and state["errorCode"] == "member_inactive"
    assert env.store.usage("A")["charged"] == 1
    assert not state["report"]
    assert SECRET not in caplog.text


def test_missing_resolver_and_legacy_database_fail_closed(tmp_path):
    store = ResearchStore(tmp_path / "empty.sqlite3")
    assert_error("unauthenticated", lambda: store.list_studies("A"))
    old = tmp_path / "anonymous.sqlite3"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE jobs(id TEXT)")
    with pytest.raises(ValueError, match="separate database"):
        ResearchStore(old)


def test_restore_before_completion_does_not_requeue_already_expired_report(env, tmp_path):
    study = env.study()
    job = env.job(study)
    backup = tmp_path / "queued-backup.sqlite3"
    with sqlite3.connect(env.path) as src, sqlite3.connect(backup) as dest:
        src.backup(dest)
    env.finish(job, SECRET)
    env.clock[0] += 101
    env.store.prune()
    restored = ResearchStore(
        backup,
        member_resolver=env.store.member_resolver,
        config=ResearchConfig(deletion_journal=env.store.journal),
        clock=lambda: env.clock[0],
    )
    assert restored.claim_next() is None
    expired = restored.get_job("A", study["id"], job["id"])
    assert expired["status"] == "complete" and expired["reportExpired"]
    assert_error("report_expired", lambda: restored.artifacts("A", study["id"], job["id"]))


def test_global_capacity_rejects_without_ledger_charge(env):
    env.store.config = ResearchConfig(max_active_jobs=1)
    a = env.study()
    b = env.study("B")
    env.job(a)
    assert_error("queue_full", lambda: env.job(b, "B"))
    assert env.store.usage("B")["accepted"] == 0


def test_repeated_study_creation_and_owner_search_are_scoped(env):
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(
                lambda _: env.store.create_study("A", SECRET, idempotency_key="study-once"),
                range(4),
            )
        )
    assert len({r["id"] for r, reused in results}) == 1
    assert sum(not reused for r, reused in results) == 1
    assert_error(
        "idempotency_conflict",
        lambda: env.store.create_study("A", "changed", idempotency_key="study-once"),
    )
    env.study("B", "only-B-name")
    assert env.store.list_studies("A", search="only-B")["total"] == 0
    assert env.store.list_studies("B", search="only-B")["total"] == 1


def test_idle_worker_performs_retention_maintenance_and_supplement_stage_is_safe(env):
    study = env.study()
    job = env.job(study)
    env.store.claim_next()
    env.store.progress(job["id"], "supplementing_1")
    assert env.store.get_job("A", study["id"], job["id"])["stage"] == "supplementing_1"
    env.store.complete(job["id"], fixture_report(SECRET), SECRET)
    env.clock[0] += 301
    assert env.store.claim_next() is None
    assert env.store.list_studies("A")["total"] == 0
    with sqlite3.connect(env.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM wb_research_jobs").fetchone()[0] == 0
