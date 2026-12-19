"""Machine API v1, readiness and private launch configuration; zero model probes."""

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_agent_tool_wallet import file_platform_os, wallet_env
from test_topic_agent_jobs import OWNER, REPORT, SOURCE, TOKEN

from sage_vllm_daily.topics import agent_app, agent_jobs
from sage_vllm_daily.topics.agent_app import JOBS_URL, create_agent_app
from sage_vllm_daily.topics.agent_auth import AgentKeyRegistry
from sage_vllm_daily.topics.agent_storage import AgentResearchStore
from sage_vllm_daily.topics.agent_wallet import AgentWallet, WalletSettings


@pytest.fixture(autouse=True)
def clean_agent_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENT_RESEARCH_"):
            monkeypatch.delenv(key)


class OfflineWorker:
    alive = True

    def start(self):
        pass

    def stop(self):
        pass

    def ready(self):
        return self.alive


def test_v1_full_contract_and_worker_wallet_readiness(tmp_path, monkeypatch):
    env = wallet_env(tmp_path)
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))
    store = AgentResearchStore(Path(env["AGENT_RESEARCH_DATA_DIR"]))
    other = "eTxP3f8WzBG0yD2_4jKmSLrCHU5vNiqY9-7As6ol"
    auth = AgentKeyRegistry({OWNER: TOKEN, "other-team": other})
    worker = OfflineWorker()
    monkeypatch.setattr(
        agent_jobs, "run_child_job", lambda *a, **k: pytest.fail("health must not probe models")
    )
    app = create_agent_app(store=store, auth=auth, worker=worker, wallet=wallet)
    headers = {"Authorization": "Bearer " + TOKEN}
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        assert client.post(JOBS_URL, json={"query": "offline"}).status_code == 401
        submitted = client.post(
            JOBS_URL, json={"query": "offline"}, headers={**headers, "Idempotency-Key": "same"}
        )
        assert submitted.status_code == 202
        url = submitted.json()["statusUrl"]
        assert (
            client.post(
                JOBS_URL, json={"query": "offline"}, headers={**headers, "Idempotency-Key": "same"}
            ).json()["id"]
            == submitted.json()["id"]
        )
        assert client.get(url, headers={"Authorization": "Bearer " + other}).status_code == 404
        job = store.claim_next()
        store.complete_job(
            job["id"], REPORT, owner_key_id=OWNER, source_commit=SOURCE, model_attempts_used=0
        )
        assert client.get(url, headers=headers).json()["quality"] == REPORT["quality"]
        for suffix in ("", "/report.md", "/report.json"):
            result = client.get(url + suffix, headers=headers)
            assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        assert client.get("/api/research/jobs", headers=headers).status_code == 404
        worker.alive = False
        assert client.get("/readyz").status_code == 503
        worker.alive = True
        assert client.get("/readyz").status_code == 200
        wallet.path.unlink()
        assert client.get("/readyz").status_code == 503
        assert not wallet.path.exists()


def test_paid_factory_default_limits_and_real_worker_liveness(tmp_path, monkeypatch):
    env = wallet_env(tmp_path)
    env["AGENT_RESEARCH_API_KEYS"] = json.dumps({OWNER: TOKEN})
    env["AGENT_RESEARCH_SOURCE_COMMIT"] = SOURCE
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    app = agent_app.create_app_from_env()
    assert app.state.store.model_attempts_per_job == 64
    # Exercise HTTP submission without allowing the real child to claim it.
    monkeypatch.setattr(app.state.store, "claim_next", lambda: None)
    with TestClient(app) as client:
        response = client.post(
            JOBS_URL, json={"query": "offline"}, headers={"Authorization": "Bearer " + TOKEN}
        )
        saved = app.state.store.get_job(response.json()["id"], owner_key_id=OWNER)
        assert saved["modelSignature"].startswith("agent-go-stages-wallet-v1/")
        assert app.state.worker.ready()
        assert client.get("/readyz").status_code == 200
        app.state.worker.stopping.set()
        assert client.get("/readyz").status_code == 503


@pytest.mark.parametrize(
    "missing",
    ["AGENT_RESEARCH_JOB_BUDGET_USD", "AGENT_RESEARCH_PRICING_VERSION", "OPENCODE_GO_API_KEY"],
)
def test_paid_factory_refuses_incomplete_execution_configuration(tmp_path, monkeypatch, missing):
    for key, value in wallet_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(ValueError):
        agent_app.create_app_from_env()


@pytest.mark.parametrize("failure", ["crash", "timeout"])
def test_paid_child_identity_parent_ack_and_death_keep_wallet_hold(tmp_path, monkeypatch, failure):
    env = wallet_env(tmp_path, job="1", daily="1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AGENT_RESEARCH_API_KEYS", json.dumps({OWNER: TOKEN}))
    monkeypatch.setenv("HTTPS_PROXY", "http://offline.invalid:1")
    child = tmp_path / "offline_child.py"
    child.write_text("""import json, os, sys, time
from pathlib import Path
from sage_vllm_daily.topics.agent_jobs import _ChildProgress
from sage_vllm_daily.topics.agent_wallet import AgentWallet, WalletSettings
p=Path(sys.argv[2]); payload=json.loads((p/'input.json').read_text())
assert 'AGENT_RESEARCH_API_KEYS' not in os.environ
assert 'HTTPS_PROXY' not in os.environ
assert payload['owner_key_id'] == 'offline-team'
assert payload['job_id']
_ChildProgress(p)('searching', 1)
w=AgentWallet(os.environ['AGENT_RESEARCH_DATA_DIR'],WalletSettings.from_env())
a=w.reserve(payload['owner_key_id'],payload['job_id'],'opencode-go','deepseek-v4.1-flash',1000000,0)
w.mark_sent(a)
if payload['query']=='crash': os._exit(23)
time.sleep(30)
""")
    store = AgentResearchStore(env["AGENT_RESEARCH_DATA_DIR"], model_attempts_per_job=64)
    submitted = store.submit_job(failure, owner_key_id=OWNER, model_signature="offline-paid")
    worker = agent_jobs.AgentResearchWorker(
        store,
        max_seconds=2,
        poll_seconds=0.01,
        terminate_grace=0.1,
        child_command=[sys.executable, str(child)],
    )
    worker._process(store.claim_next())
    job = store.get_job(submitted.job["id"], owner_key_id=OWNER)
    assert job["status"] == "failed" and job["retryable"] is False
    assert job["modelAttemptsUsed"] == 1
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))
    row = wallet.attempts(OWNER, job["id"])[0]
    assert row["state"] == "sent" and row["cost"] == 1_000_000_000


def interrupted_paid_job(tmp_path, state):
    env = wallet_env(tmp_path)
    wallet = AgentWallet(env["AGENT_RESEARCH_DATA_DIR"], WalletSettings.from_env(env))
    store = AgentResearchStore(wallet.path.parent)
    job = store.submit_job(
        "interrupted paid research", owner_key_id=OWNER, model_signature="offline"
    ).job
    assert store.claim_next()["id"] == job["id"]
    store.record_model_attempts(job["id"], owner_key_id=OWNER, model_attempts_used=1)
    attempt = wallet.reserve(OWNER, job["id"], "opencode-go", "deepseek-v4.1-flash", 100, 50)
    if state != "reserved":
        wallet.mark_sent(attempt)
    if state == "unknown":
        wallet.unknown(attempt)
    rows = wallet.attempts(OWNER, job["id"])
    assert len(rows) == 1 and rows[0]["state"] == state
    return store, wallet, job, rows


@pytest.mark.parametrize("state", ["reserved", "sent", "unknown"])
def test_paid_recovery_detects_persisted_wallet_without_env_or_injection(tmp_path, state):
    store, wallet, job, rows = interrupted_paid_job(tmp_path, state)
    # No budget environment is set. Reopening an existing paid store must still
    # never advertise an interrupted/unknown payment as safe to resubmit.
    restarted = AgentResearchStore(store.data_dir)
    assert restarted.recover_orphaned_running() == 1
    assert restarted.recover_orphaned_running() == 0
    failed = restarted.get_job(job["id"], owner_key_id=OWNER)
    assert failed["status"] == "failed" and failed["retryable"] is False
    assert failed["errorCode"] == "worker_interrupted" and failed["modelAttemptsUsed"] == 1
    assert restarted.claim_next() is None
    reopened = AgentWallet(wallet.path.parent, wallet.settings)
    assert reopened.attempts(OWNER, job["id"]) == rows


@pytest.mark.parametrize("state", ["reserved", "sent", "unknown", "missing-wallet"])
def test_paid_startup_recovery_keeps_holds_and_queued_jobs_without_model_probe(
    tmp_path, monkeypatch, state
):
    store, wallet, job, rows = interrupted_paid_job(
        tmp_path, "unknown" if state == "missing-wallet" else state
    )
    queued = store.submit_job(
        "queued paid research", owner_key_id=OWNER, model_signature="offline"
    ).job
    restarted = AgentResearchStore(store.data_dir)
    if state == "missing-wallet":
        wallet.path.unlink()
    else:
        wallet = AgentWallet(wallet.path.parent, wallet.settings)
    calls = []
    monkeypatch.setattr(agent_jobs, "run_child_job", lambda *a, **k: calls.append(1))
    # Keep the real worker thread and startup lock, but pause new queue claims.
    monkeypatch.setattr(restarted, "claim_next", lambda: None)
    worker = agent_jobs.AgentResearchWorker(restarted, poll_seconds=0.01)
    app = create_agent_app(
        store=restarted, auth=AgentKeyRegistry({OWNER: TOKEN}), worker=worker, wallet=wallet
    )
    with TestClient(app) as client:
        response = client.get(
            JOBS_URL + "/" + job["id"], headers={"Authorization": "Bearer " + TOKEN}
        )
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        failed = response.json()
        assert failed["status"] == "failed" and failed["retryable"] is False
        assert failed["errorCode"] == "worker_interrupted"
        assert restarted.get_job(job["id"], owner_key_id=OWNER)["modelAttemptsUsed"] == 1
        assert restarted.get_job(queued["id"], owner_key_id=OWNER)["status"] == "queued"
        assert restarted.recover_orphaned_running(paid_execution=True) == 0
        if state == "missing-wallet":
            assert client.get("/readyz").status_code == 503 and not wallet.path.exists()
        else:
            assert client.get("/readyz").status_code == 200
            assert wallet.attempts(OWNER, job["id"]) == rows
    assert calls == [] and not worker.ready()


def launcher():
    path = Path(__file__).resolve().parents[1] / "scripts/run_agent_research_server.py"
    spec = importlib.util.spec_from_file_location("offline_agent_launcher", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def private_config(tmp_path, **updates):
    config = wallet_env(tmp_path)
    config.pop("AGENT_RESEARCH_BUDGET_ENABLED")
    config.update(
        AGENT_RESEARCH_API_KEYS=json.dumps({OWNER: TOKEN}), AGENT_RESEARCH_SOURCE_COMMIT=SOURCE
    )
    config.update(updates)
    path = tmp_path / "private.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    return path


def test_launcher_execs_only_machine_factory_and_cleans_inherited_environment(
    tmp_path, monkeypatch
):
    module = launcher()
    path = private_config(tmp_path)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "GENNOVA_9470_API_KEY",
        "UNRELATED_API_KEY",
        "PYTHONSTARTUP",
    ):
        monkeypatch.setenv(key, "offline-sentinel")
    captured = {}

    def intercept(executable, arguments, environment):
        captured.update(executable=executable, arguments=arguments, environment=environment)
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(module.os, "execve", intercept)
    monkeypatch.setattr(module.sys, "argv", ["run_agent_research_server.py", "--config", str(path)])
    with pytest.raises(RuntimeError, match="exec intercepted"):
        module.main()
    assert "sage_vllm_daily.topics.agent_app:create_app_from_env" in captured["arguments"]
    assert "sage_vllm_daily.topics.api:app" not in captured["arguments"]
    assert captured["environment"]["AGENT_RESEARCH_BUDGET_ENABLED"] == "1"
    assert captured["environment"]["AGENT_RESEARCH_START_WORKER"] == "1"
    child = agent_jobs.build_child_environment(captured["environment"])
    assert (
        child["AGENT_RESEARCH_BUDGET_ENABLED"] == "1"
        and child["OPENCODE_GO_API_KEY"] == "offline-model-key"
    )
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "GENNOVA_9470_API_KEY",
        "AGENT_RESEARCH_API_KEYS",
        "UNRELATED_API_KEY",
        "PYTHONSTARTUP",
    ):
        assert key not in child


@pytest.mark.parametrize(
    "fault",
    ["permissions", "unknown", "disabled", "budget", "duplicate", "symlink", "source", "worker"],
)
def test_launcher_rejects_unsafe_or_incomplete_private_configuration(tmp_path, monkeypatch, fault):
    module = launcher()
    path = private_config(tmp_path)
    if fault == "permissions":
        path.chmod(0o644)
        if os.name != "posix":
            monkeypatch.setattr(module, "os", file_platform_os("posix", mode=stat.S_IFREG | 0o644))
    elif fault == "symlink":
        target = path
        path = tmp_path / "link.json"
        path.symlink_to(target)
    elif fault == "duplicate":
        path.write_text('{"AGENT_RESEARCH_DATA_DIR":"one","AGENT_RESEARCH_DATA_DIR":"two"}')
    else:
        data = json.loads(path.read_text())
        if fault == "unknown":
            data["RESEARCH_DATA_DIR"] = "/human"
        elif fault == "disabled":
            data["AGENT_RESEARCH_BUDGET_ENABLED"] = "0"
        elif fault == "budget":
            del data["AGENT_RESEARCH_JOB_BUDGET_USD"]
        elif fault == "source":
            del data["AGENT_RESEARCH_SOURCE_COMMIT"]
        else:
            data["AGENT_RESEARCH_START_WORKER"] = "0"
        path.write_text(json.dumps(data))
    with pytest.raises(Exception):
        module.load_environment(path)


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o620, 0o604, 0o602, 0o644])
def test_launcher_platform_permissions_remain_strict_on_posix(
    tmp_path, monkeypatch, platform, mode
):
    module = launcher()
    path = private_config(tmp_path)
    path.chmod(mode)
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == mode
    simulated_mode = None if os.name == "posix" else stat.S_IFREG | mode
    monkeypatch.setattr(module, "os", file_platform_os(platform, mode=simulated_mode))
    if platform == "posix" and mode != 0o600:
        with pytest.raises(ValueError):
            module.load_environment(path)
    else:
        assert module.load_environment(path)["AGENT_RESEARCH_START_WORKER"] == "1"


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("fault", ["owner", "not-regular"])
def test_launcher_owner_and_regular_file_checks(tmp_path, monkeypatch, platform, fault):
    module = launcher()
    path = private_config(tmp_path)
    mode = stat.S_IFDIR | 0o600 if fault == "not-regular" else stat.S_IFREG | 0o600
    monkeypatch.setattr(
        module, "os", file_platform_os(platform, mode=mode, foreign_owner=fault == "owner")
    )
    if platform == "posix" or fault == "not-regular":
        with pytest.raises(ValueError):
            module.load_environment(path)
    else:
        assert module.load_environment(path)["AGENT_RESEARCH_START_WORKER"] == "1"


def old_v1_database(tmp_path, monkeypatch):
    """Create the exact B2a base schema, without the new extension or callbacks."""
    import hashlib
    import sqlite3

    from sage_vllm_daily.topics import agent_storage

    # Pinned to the real SQL tuple at frozen B2a 488ff898, not a reduced mock DB.
    assert (
        hashlib.sha256(json.dumps(agent_storage._SCHEMA).encode()).hexdigest()
        == "c7501915e6ee9ed553cbd1deb50b482ee18851deb2870fc27a4c6d297d131c98"
    )
    with monkeypatch.context() as patch:
        patch.setattr(agent_storage, "_migrate_webhooks", lambda _: None)
        patch.setattr(AgentResearchStore, "_enqueue_webhook", staticmethod(lambda *a: None))
        store = AgentResearchStore(tmp_path / "legacy")
        completed = store.submit_job(
            "legacy completed",
            owner_key_id=OWNER,
            model_signature="legacy",
            idempotency_key="old-key",
        ).job
        store.claim_next()
        store.complete_job(
            completed["id"], REPORT, owner_key_id=OWNER, source_commit=SOURCE, model_attempts_used=2
        )
        pending = store.submit_job(
            "legacy pending", owner_key_id=OWNER, model_signature="legacy"
        ).job
    with sqlite3.connect(store.path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'agent_webhook_%'"
        ).fetchall()
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    return store, completed, pending


def test_real_v1_migration_preserves_data_artifacts_and_idempotency(tmp_path, monkeypatch):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    old, completed, pending = old_v1_database(tmp_path, monkeypatch)
    structured = old.get_job(completed["id"], owner_key_id=OWNER)
    markdown = old.read_report_artifact(completed["id"], owner_key_id=OWNER, fmt="md")
    with ThreadPoolExecutor(max_workers=4) as pool:
        upgraded = list(pool.map(lambda _: AgentResearchStore(old.data_dir), range(8)))
    new = upgraded[0]
    assert new.get_job(completed["id"], owner_key_id=OWNER) == structured
    assert new.get_job(pending["id"], owner_key_id=OWNER) == pending
    assert new.read_report_artifact(completed["id"], owner_key_id=OWNER, fmt="md") == markdown
    replay = new.submit_job(
        "legacy completed", owner_key_id=OWNER, model_signature="legacy", idempotency_key="old-key"
    )
    assert replay.idempotent_replay and replay.job["id"] == completed["id"]
    with sqlite3.connect(new.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT version FROM agent_webhook_schema").fetchall() == [(1,)]
        assert db.execute("SELECT count(*) FROM agent_webhook_outbox").fetchone()[0] == 0


def test_additive_migration_failure_rolls_back_and_partial_extension_is_rejected(
    tmp_path, monkeypatch
):
    import sqlite3

    from sage_vllm_daily.topics import agent_storage
    from sage_vllm_daily.topics.agent_storage import AgentDatabaseError

    old, completed, _ = old_v1_database(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(
            agent_storage, "_WEBHOOK_SCHEMA", (*agent_storage._WEBHOOK_SCHEMA, "INVALID SQL")
        )
        with pytest.raises(AgentDatabaseError):
            AgentResearchStore(old.data_dir)
    with sqlite3.connect(old.path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'agent_webhook_%'"
        ).fetchall()
        assert (
            db.execute("SELECT status FROM jobs WHERE id=?", (completed["id"],)).fetchone()[0]
            == "complete"
        )
        db.execute("CREATE TABLE agent_webhook_schema(version INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO agent_webhook_schema VALUES(1)")
    with pytest.raises(AgentDatabaseError):
        AgentResearchStore(old.data_dir)


def test_registered_webhook_ids_are_owner_scoped_and_part_of_idempotency(tmp_path):
    from test_agent_tool_webhook import SECRET, URL

    from sage_vllm_daily.topics.agent_webhook import WebhookRegistry

    store = AgentResearchStore(tmp_path / "machine")
    other = "eTxP3f8WzBG0yD2_4jKmSLrCHU5vNiqY9-7As6ol"
    registry = WebhookRegistry(
        {
            OWNER: {
                "rsi": {"url": URL, "secret": SECRET},
                "alternative": {"url": URL + "-alt", "secret": SECRET},
            }
        }
    )
    app = create_agent_app(
        store=store, auth=AgentKeyRegistry({OWNER: TOKEN, "other": other}), webhooks=registry
    )
    headers = {"Authorization": "Bearer " + TOKEN, "Idempotency-Key": "stable-key"}
    with TestClient(app) as client:
        for invalid in ("missing", "", "../rsi", 1):
            assert (
                client.post(
                    JOBS_URL, json={"query": "offline", "webhook_id": invalid}, headers=headers
                ).status_code
                == 422
            )
        assert (
            client.post(
                JOBS_URL,
                json={"query": "offline", "webhook_id": "rsi"},
                headers={"Authorization": "Bearer " + other},
            ).status_code
            == 422
        )
        for field in ("webhook_url", "webhook_secret", "headers", "proxy"):
            assert (
                client.post(
                    JOBS_URL, json={"query": "offline", field: "forbidden"}, headers=headers
                ).status_code
                == 422
            )
        submitted = client.post(
            JOBS_URL, json={"query": "offline", "webhook_id": "rsi"}, headers=headers
        )
        assert submitted.status_code == 202
        repeated = client.post(
            JOBS_URL, json={"query": "offline", "webhook_id": "rsi"}, headers=headers
        )
        assert (
            repeated.json()["id"] == submitted.json()["id"] and repeated.json()["idempotentReplay"]
        )
        assert (
            client.post(
                JOBS_URL, json={"query": "offline", "webhook_id": "alternative"}, headers=headers
            ).status_code
            == 409
        )
        assert client.post(JOBS_URL, json={"query": "offline"}, headers=headers).status_code == 409
        detail = client.get(submitted.json()["statusUrl"], headers=headers)
        assert detail.json()["webhook"]["status"] == "waiting"
        assert URL not in detail.text and SECRET not in detail.text and TOKEN not in detail.text
        assert (
            client.get(
                submitted.json()["statusUrl"], headers={"Authorization": "Bearer " + other}
            ).status_code
            == 404
        )


def test_same_endpoint_cache_does_not_emit_another_logical_event(tmp_path):
    store = AgentResearchStore(tmp_path / "machine")
    job = store.submit_job(
        "cached research", owner_key_id=OWNER, model_signature="offline", webhook_id="rsi"
    ).job
    store.claim_next()
    store.complete_job(
        job["id"], REPORT, owner_key_id=OWNER, source_commit=SOURCE, model_attempts_used=0
    )
    before = store.webhook_delivery(job["id"], owner_key_id=OWNER)
    cached = store.submit_job(
        "cached research", owner_key_id=OWNER, model_signature="offline", webhook_id="rsi"
    )
    assert cached.cached and cached.job["id"] == job["id"]
    assert store.webhook_delivery(job["id"], owner_key_id=OWNER) == before
    other = store.submit_job(
        "cached research", owner_key_id=OWNER, model_signature="offline", webhook_id="alternative"
    )
    assert other.job["id"] != job["id"]


def test_private_launcher_accepts_registration_but_never_forwards_it_to_model_child(tmp_path):
    from test_agent_tool_webhook import SECRET, URL

    from sage_vllm_daily.topics.agent_webhook import WEBHOOK_ENV

    path = private_config(
        tmp_path, **{WEBHOOK_ENV: json.dumps({OWNER: {"rsi": {"url": URL, "secret": SECRET}}})}
    )
    environment = launcher().load_environment(path)
    assert WEBHOOK_ENV in environment
    child = agent_jobs.build_child_environment(environment)
    assert WEBHOOK_ENV not in child and SECRET not in json.dumps(child)
