"""Actual composed HTTP sessions, SQLite, existing worker and report formats."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("sage_vllm_daily.workbench.auth.service", reason="Requires T01 PR #84")
pytest.importorskip("sage_vllm_daily.workbench.research.storage", reason="Requires T02 PR #85")
from fastapi.testclient import TestClient
from workbench_acceptance_support import (
    ORIGIN,
    STUDIES,
    acceptance,
    headers,
    job,
    login,
    study,
    wait_job,
)

from sage_vllm_daily.workbench.app import create_app
from sage_vllm_daily.workbench.auth import GitHubIdentity


def test_owned_multistudy_multireport_chain_and_all_direct_links(tmp_path):
    with acceptance(tmp_path) as env:
        a, b = env.alice, env.bob
        first = study(a, key="recover-study")
        replay = study(a, key="recover-study")
        assert replay["id"] == first["id"]
        assert (a.get("/api/research/usage").json())["charged"] == 0
        second = study(a)
        assert first["id"] != second["id"]
        one = job(a, first["id"], "PRIVATE_QUERY_FIRST")
        one = wait_job(a, first["id"], one["id"])
        two = job(a, first["id"], "PRIVATE_QUERY_SECOND")
        two = wait_job(a, first["id"], two["id"])
        repeated = job(a, first["id"], "PRIVATE_QUERY_FIRST")
        repeated = wait_job(a, first["id"], repeated["id"])
        assert len({one["id"], two["id"], repeated["id"]}) == 3
        assert a.get(f"{STUDIES}/{first['id']}").json()["reportCount"] == 3
        assert a.get(f"{STUDIES}/{second['id']}/jobs").json()["total"] == 0
        bstudy = study(b)
        bjob = wait_job(b, bstudy["id"], job(b, bstudy["id"], "PRIVATE_QUERY_FIRST")["id"])
        assert bjob["id"] not in {one["id"], repeated["id"]}
        anonymous = env.client()
        direct = [
            f"{STUDIES}/{first['id']}",
            f"{STUDIES}/{first['id']}/jobs",
            f"{STUDIES}/{first['id']}/jobs/{one['id']}",
        ]
        for url in direct:
            assert b.get(url).status_code == 404
            assert env.admin.get(url).status_code == 404
            assert anonymous.get(url).status_code == 401
        for fmt, url in one["report"].items():
            for download in ("0", "1"):
                target = url + "?download=" + download
                owner = a.get(target)
                assert owner.status_code == 200
                assert owner.headers["cache-control"] == "no-store"
                assert ("attachment" in owner.headers["content-disposition"]) == (download == "1")
                if fmt == "json":
                    assert owner.json()["query"] == "PRIVATE_QUERY_FIRST"
                    assert (
                        owner.json()["version"]
                        != a.get(repeated["report"]["json"]).json()["version"]
                    )
                if fmt == "pdf":
                    assert owner.content.startswith(b"%PDF")
                for other in (b, env.admin):
                    assert other.get(target).status_code == 404
                    assert other.head(target).status_code == 404
                assert anonymous.get(target).status_code == 401
                assert anonymous.head(target).status_code == 401
            wrong_parent = url.replace(first["id"], second["id"])
            assert a.get(wrong_parent).status_code == 404
            mixed_account = bjob["report"][fmt].replace(bstudy["id"], first["id"])
            assert a.get(mixed_account).status_code == 404
        forged = a.post(
            STUDIES,
            json={"name": "x", "owner_user_id": env.bob_member["user_id"]},
            headers=headers(a, "forged"),
        )
        assert forged.status_code == 422
        assert (
            a.post(
                f"{STUDIES}/{bstudy['id']}/jobs",
                json={"query": "PRIVATE", "days": 30},
                headers=headers(a, "other-owner"),
            ).status_code
            == 404
        )
        assert "PRIVATE" not in b.get(f"{STUDIES}/{first['id']}").text


def test_admin_privacy_disable_reenable_rename_and_all_device_logout(tmp_path):
    with acceptance(tmp_path) as env:
        a, m = env.alice, env.admin
        owned = study(a)
        report = wait_job(a, owned["id"], job(a, owned["id"])["id"])
        second_device = env.client()
        assert login(second_device, env.provider, "alice").status_code == 200
        for url in (
            "/api/admin/members",
            "/api/admin/research/queue",
            "/api/admin/research/usage",
            "/api/admin/audit",
        ):
            response = m.get(url)
            assert response.status_code == 200, response.text
            assert "PRIVATE_" not in response.text
            assert a.get(url).status_code == 403
        assert m.get(report["report"]["html"]).status_code == 404
        env.policy(env.alice_member, status="disabled")
        for client in (a, second_device):
            for url in (
                STUDIES,
                report["report"]["html"],
                report["report"]["pdf"],
                report["report"]["json"],
            ):
                assert client.get(url).status_code in {401, 403}
        env.policy(env.alice_member, status="active")
        assert a.get(STUDIES).status_code in {401, 403}
        assert second_device.get(STUDIES).status_code in {401, 403}
        env.provider.accounts["alice"] = GitHubIdentity(1201, "renamed-acceptance-alice")
        assert (
            login(a, env.provider, "alice").json()["member"]["user_id"]
            == env.alice_member["user_id"]
        )
        assert a.get(f"{STUDIES}/{owned['id']}").status_code == 200
        assert login(second_device, env.provider, "alice").status_code == 200
        assert a.post("/api/session/logout", headers=headers(a)).status_code == 204
        assert a.get(STUDIES).status_code == 401
        assert second_device.get(STUDIES).status_code == 200
        assert login(a, env.provider, "alice").status_code == 200
        assert (
            second_device.post(
                "/api/session/logout-all", headers=headers(second_device)
            ).status_code
            == 204
        )
        assert a.get(STUDIES).status_code == 401
        assert second_device.get(STUDIES).status_code == 401


def test_real_session_quota_race_idempotency_and_background_continuation(tmp_path):
    with acceptance(tmp_path) as env:
        a = env.alice
        env.policy(env.alice_member, daily_generation_limit=2, active_job_limit=1)
        one, two = study(a), study(a)
        env.generation.release.clear()
        first_headers = headers(a, "race-one")
        second_device = env.client()
        assert login(second_device, env.provider, "alice").status_code == 200
        second_headers = headers(second_device, "race-two")

        def submit(client, target, h):
            return client.post(
                f"{STUDIES}/{target}/jobs", json={"query": "HOLD_PRIVATE", "days": 30}, headers=h
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(submit, a, one["id"], first_headers)
            other = pool.submit(submit, second_device, two["id"], second_headers)
            results = [
                (future.result(), a, one, first_headers),
                (other.result(), second_device, two, second_headers),
            ]
        accepted = [row for row in results if row[0].status_code == 202]
        rejected = [row for row in results if row[0].status_code != 202]
        assert len(accepted) == len(rejected) == 1
        assert rejected[0][0].status_code in {409, 429}
        response, owner, target, h = accepted[0]
        original = response.json()
        assert submit(owner, target["id"], h).json()["id"] == original["id"]
        assert job(owner, target["id"], "HOLD_PRIVATE")["id"] == original["id"]
        wrong = owner.post(
            f"{STUDIES}/{target['id']}/jobs",
            json={"query": "CHANGED_PRIVATE", "days": 30},
            headers=h,
        )
        assert wrong.status_code == 409
        opposite = two if target["id"] == one["id"] else one
        wrong_parent = owner.post(
            f"{STUDIES}/{opposite['id']}/jobs",
            json={"query": "HOLD_PRIVATE", "days": 30},
            headers=h,
        )
        assert wrong_parent.status_code == 409
        assert a.get("/api/research/usage").json()["charged"] == 1
        # Closing this browser client does not own or cancel the service worker.
        owner.close()
        env.generation.release.set()
        reconnected = env.client()
        assert login(reconnected, env.provider, "alice").status_code == 200
        completed = wait_job(reconnected, target["id"], original["id"])
        assert completed["status"] == "complete"
        assert reconnected.get(STUDIES).json()["total"] == 2
        env.policy(env.alice_member, daily_generation_limit=1)
        assert (
            reconnected.post(
                f"{STUDIES}/{opposite['id']}/jobs",
                json={"query": "PRIVATE_NEXT", "days": 30},
                headers=headers(reconnected, "after-cap"),
            ).status_code
            == 429
        )
        assert reconnected.get("/api/research/usage").json()["charged"] == 1


def test_failure_retry_delete_and_independent_retention(tmp_path):
    with acceptance(tmp_path) as env:
        a = env.alice
        owned = study(a)
        one = wait_job(a, owned["id"], job(a, owned["id"], "PRIVATE_OLD_REPORT")["id"])
        env.clock[0] += 45 * 86400
        assert login(a, env.provider, "alice").status_code == 200
        two = wait_job(a, owned["id"], job(a, owned["id"], "PRIVATE_NEW_REPORT")["id"])
        failed = wait_job(
            a, owned["id"], job(a, owned["id"], "FAIL_ONCE_PRIVATE")["id"], status="failed"
        )
        assert "PRIVATE_EXCEPTION" not in json.dumps(failed)
        assert a.get(f"{STUDIES}/{owned['id']}").json()["reportCount"] == 2
        retried = a.post(
            f"{STUDIES}/{owned['id']}/jobs/{failed['id']}/retry",
            json={},
            headers=headers(a, "retry-same-study"),
        )
        assert retried.status_code == 202
        done = wait_job(a, owned["id"], retried.json()["id"])
        assert done["retryOf"] == failed["id"] and done["studyId"] == owned["id"]
        assert a.get(f"{STUDIES}/{owned['id']}").json()["reportCount"] == 3
        env.clock[0] += 46 * 86400
        assert login(a, env.provider, "alice").status_code == 200
        assert a.get(one["report"]["html"]).status_code == 410
        assert a.get(two["report"]["html"]).status_code == 200
        assert a.get(f"{STUDIES}/{owned['id']}").json()["reportCount"] == 2
        assert login(env.bob, env.provider, "bob").status_code == 200
        assert (
            env.bob.delete(
                f"{STUDIES}/{owned['id']}/jobs/{two['id']}", headers=headers(env.bob)
            ).status_code
            == 404
        )
        assert (
            a.delete(f"{STUDIES}/{owned['id']}/jobs/{two['id']}", headers=headers(a)).status_code
            == 204
        )
        assert a.get(two["report"]["html"]).status_code == 404
        assert a.get(done["report"]["html"]).status_code == 200
        env.clock[0] += 181 * 86400
        env.app.state.research_store.prune()
        assert login(a, env.provider, "alice").status_code == 200
        assert a.get(f"{STUDIES}/{owned['id']}").status_code == 404


@pytest.mark.parametrize("options", [{"maintenance": True}, {"minimum_free_bytes": 10**15}])
def test_capacity_maintenance_refuses_before_charging_and_preserves_history(tmp_path, options):
    with acceptance(tmp_path, **options) as env:
        a = env.alice
        owned = study(a)
        assert env.admin.get("/readyz").status_code == 503
        response = a.post(
            f"{STUDIES}/{owned['id']}/jobs",
            json={"query": "PRIVATE", "days": 30},
            headers=headers(a, "not-accepted"),
        )
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert a.get("/api/research/usage").json()["charged"] == 0
        assert a.get(f"{STUDIES}/{owned['id']}").status_code == 200


def test_restart_recovers_queue_interruptions_and_complete_reports(tmp_path):
    with acceptance(tmp_path) as env:
        a = env.alice
        owned = study(a)
        complete = wait_job(a, owned["id"], job(a, owned["id"])["id"])
        config, auth, provider, generator, clock = (
            env.config,
            env.auth_config,
            env.provider,
            env.generation,
            env.clock,
        )
        member = env.alice_member["user_id"]
        old_store = env.app.state.research_store
    running, _ = old_store.enqueue(
        member, owned["id"], "PRIVATE_INTERRUPTED", idempotency_key="interrupted"
    )
    assert old_store.claim_next()["id"] == running["id"]
    queued, _ = old_store.enqueue(member, owned["id"], "PRIVATE_QUEUED", idempotency_key="queued")
    app = create_app(
        config=config,
        auth_config=auth,
        github=provider,
        query=generator,
        pdf_renderer=lambda report, output: output.write_bytes(b"%PDF-controlled"),
        clock=lambda: clock[0],
    )
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert login(client, provider, "alice").status_code == 200
        assert client.get(complete["report"]["html"]).status_code == 200
        interrupted = client.get(f"{STUDIES}/{owned['id']}/jobs/{running['id']}").json()
        assert interrupted["status"] == "failed" and interrupted["errorCode"] == "interrupted"
        assert wait_job(client, owned["id"], queued["id"])["status"] == "complete"
        assert client.get(STUDIES).json()["total"] == 1


def test_global_capacity_active_delete_and_deleted_confirmation_never_regenerate(tmp_path):
    with acceptance(tmp_path, global_active_limit=1) as env:
        a, b = env.alice, env.bob
        owned, bstudy = study(a), study(b)
        env.generation.release.clear()
        original = job(a, owned["id"], "HOLD_PRIVATE_DELETE", key="deleted-confirmation")
        assert a.delete(f"{STUDIES}/{owned['id']}", headers=headers(a)).status_code == 409
        capacity = b.post(
            f"{STUDIES}/{bstudy['id']}/jobs",
            json={"query": "PRIVATE_CAPACITY", "days": 30},
            headers=headers(b, "global-capacity"),
        )
        assert capacity.status_code == 429 and capacity.json()["detail"]["code"] == "queue_full"
        assert b.get("/api/research/usage").json()["charged"] == 0
        env.generation.release.set()
        done = wait_job(a, owned["id"], original["id"])
        assert (
            a.delete(f"{STUDIES}/{owned['id']}/jobs/{done['id']}", headers=headers(a)).status_code
            == 204
        )
        replay = a.post(
            f"{STUDIES}/{owned['id']}/jobs",
            json={"query": "HOLD_PRIVATE_DELETE", "days": 30},
            headers=headers(a, "deleted-confirmation"),
        )
        assert replay.status_code == 410
        assert a.get(f"{STUDIES}/{owned['id']}/jobs").json()["total"] == 0
        assert a.get("/api/research/usage").json()["charged"] == 1
        assert a.delete(f"{STUDIES}/{owned['id']}", headers=headers(a)).status_code == 204
        assert a.get(f"{STUDIES}/{owned['id']}").status_code == 404


def test_expired_session_does_not_cancel_generation_and_second_process_is_rejected(tmp_path):
    with acceptance(tmp_path) as env:
        a = env.alice
        owned = study(a)
        csrf_missing = a.post(
            STUDIES,
            json={"name": "PRIVATE"},
            headers={"Origin": ORIGIN, "Idempotency-Key": "no-csrf"},
        )
        assert csrf_missing.status_code == 403
        env.generation.release.clear()
        original = job(a, owned["id"], "HOLD_PRIVATE_EXPIRY")
        env.clock[0] += 8 * 86400
        assert a.get(STUDIES).status_code == 401
        assert a.get(f"{STUDIES}/{owned['id']}/jobs/{original['id']}").status_code == 401
        env.generation.release.set()
        assert login(a, env.provider, "alice").status_code == 200
        assert wait_job(a, owned["id"], original["id"])["status"] == "complete"
        duplicate = create_app(
            config=env.config,
            auth_config=env.auth_config,
            github=env.provider,
            query=env.generation,
        )
        with pytest.raises(RuntimeError, match="already in use"):
            with TestClient(duplicate, base_url=ORIGIN):
                pass
        assert env.admin.get("/readyz").status_code == 200


def test_missing_initialized_database_cannot_silently_create_an_empty_history(tmp_path):
    from sage_vllm_daily.workbench.app import _prepare_directory

    with acceptance(tmp_path) as env:
        study(env.alice)
        config = env.config
    assert (config.data_dir / ".workbench-initialized").is_file()
    config.database.unlink()
    with pytest.raises(ValueError, match="persistent database is missing"):
        _prepare_directory(config)
    assert not config.database.exists()
