"""Controlled composed HTTP checks for safe admin metadata and real data semantics."""

import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("sage_vllm_daily.workbench.auth.service", reason="Requires T01 PR #84")
pytest.importorskip("sage_vllm_daily.workbench.research.storage", reason="Requires T02 PR #85")

from workbench_acceptance_support import STUDIES, acceptance, headers, job, study, wait_job

from sage_vllm_daily.workbench.admin import with_member_logins


def test_audit_distinguishes_actor_from_target_without_inventing_member_update(tmp_path):
    with acceptance(tmp_path) as env:
        admin_id = env.admin.get("/api/session").json()["member"]["user_id"]
        env.policy(env.alice_member, daily_generation_limit=8, active_job_limit=2)
        payload = env.admin.get("/api/admin/audit").json()
        event = next(item for item in payload["events"] if item["action"] == "member.update")
        assert event["userId"] == event["actorUserId"] == admin_id
        assert event["actorType"] == "member"
        assert event["actorGithubLogin"] == "acceptance-admin"
        assert event["targetUserId"] == env.alice_member["user_id"]
        assert event["targetGithubLogin"] == "acceptance-alice"
        assert event["action"] == "member.update" and event["result"] == "success"
        assert event["studyId"] is None and event["jobId"] is None
        bootstrap = next(
            item for item in payload["events"] if item["action"] == "administrator.bootstrap"
        )
        assert bootstrap["actorType"] == "system" and bootstrap["actorUserId"] is None
        assert bootstrap["targetUserId"] == admin_id


def test_worker_completion_and_failure_are_system_events_with_preserved_results(tmp_path):
    with acceptance(tmp_path) as env:
        owned = study(env.alice)
        complete = wait_job(env.alice, owned["id"], job(env.alice, owned["id"])["id"])
        failed = wait_job(
            env.alice,
            owned["id"],
            job(env.alice, owned["id"], "FAIL_ONCE_PRIVATE_QUERY")["id"],
            "failed",
        )
        response = env.admin.get("/api/admin/audit")
        assert "PRIVATE_" not in response.text
        for action, record in (("job.complete", complete), ("job.fail", failed)):
            event = next(
                item
                for item in response.json()["events"]
                if item["action"] == action and item["jobId"] == record["id"]
            )
            assert event["actorType"] == "system"
            assert event["actorUserId"] is None and event["actorGithubLogin"] is None
            assert event["targetUserId"] == event["userId"] == env.alice_member["user_id"]
            assert event["targetGithubLogin"] == "acceptance-alice"
            # Audit-write success is not a claim that generation succeeded.
            assert event["result"] == "ok"
        assert failed["status"] == "failed"
        assert env.admin.get(complete["report"]["html"]).status_code == 404
        assert env.bob.get(complete["report"]["html"]).status_code == 404


def test_unknown_actor_and_unresolved_target_remain_explicit_not_system(tmp_path):
    with acceptance(tmp_path) as env:
        with sqlite3.connect(env.config.database) as conn:
            conn.executemany(
                "INSERT INTO wb_auth_audit VALUES (?,?,?,?,?,?)",
                [
                    (
                        "controlled-missing",
                        None,
                        "member.update",
                        None,
                        env.clock[0] + 2,
                        "success",
                    ),
                    ("controlled-name-match", None, "job.complete", None, env.clock[0] + 3, "ok"),
                    (
                        "controlled-unresolved",
                        "missing-actor",
                        "member.update",
                        "missing-target",
                        env.clock[0] + 4,
                        "success",
                    ),
                ],
            )
        events = {item["id"]: item for item in env.admin.get("/api/admin/audit").json()["events"]}
        for key in ("controlled-missing", "controlled-name-match"):
            assert events[key]["actorType"] == "unknown"
            assert events[key]["actorUserId"] is None
            assert events[key]["actorGithubLogin"] is None
            assert events[key]["targetUserId"] is None
        unresolved = events["controlled-unresolved"]
        assert unresolved["actorType"] == "member"
        assert unresolved["actorUserId"] == "missing-actor"
        assert unresolved["targetUserId"] == "missing-target"
        assert unresolved["actorGithubLogin"] is None
        assert unresolved["targetGithubLogin"] is None
        assert unresolved["action"] == "member.update"


def test_audit_paginates_both_real_tables_without_omission_or_duplicate(tmp_path):
    with acceptance(tmp_path) as env:
        before = env.admin.get("/api/admin/audit").json()["total"]
        with sqlite3.connect(env.config.database) as conn:
            conn.executemany(
                "INSERT INTO wb_auth_audit VALUES (?,?,?,?,?,?)",
                [
                    (
                        f"controlled-page-{index:03d}",
                        None,
                        "controlled.event",
                        None,
                        env.clock[0] + index,
                        "success",
                    )
                    for index in range(65)
                ],
            )
            conn.executemany(
                "INSERT INTO wb_research_audit(actor_user_id,action,at,result) VALUES (?,?,?,'ok')",
                [
                    (env.alice_member["user_id"], "controlled.research", env.clock[0] + index)
                    for index in range(12)
                ],
            )
        offset, items = 0, []
        while True:
            response = env.admin.get("/api/admin/audit", params={"offset": offset, "limit": 7})
            assert response.status_code == 200
            payload = response.json()
            assert payload["total"] == before + 77
            items.extend(payload["events"])
            if payload["next_offset"] is None:
                break
            assert payload["next_offset"] == offset + 7
            offset = payload["next_offset"]
        assert len(items) == before + 77
        assert len({item["id"] for item in items}) == len(items)
        keys = [(item["createdAt"], item["id"]) for item in items]
        assert keys == sorted(
            keys, key=lambda item: (-datetime.fromisoformat(item[0]).timestamp(), item[1])
        )
        assert env.admin.get("/api/admin/audit?limit=0").status_code == 422
        assert env.admin.get("/api/admin/audit?limit=101").status_code == 422
        assert env.admin.get("/api/admin/audit?offset=-1").status_code == 422


def test_queue_retains_measured_timing_order_and_names_without_private_content(tmp_path):
    with acceptance(tmp_path) as env:
        env.generation.release.clear()
        try:
            first_study, second_study = study(env.alice), study(env.bob)
            first = job(env.alice, first_study["id"], "HOLD_PRIVATE_RUNNING")
            assert env.generation.started.wait(2)
            env.clock[0] += 120
            second = job(env.bob, second_study["id"], "PRIVATE_QUEUED")
            env.clock[0] += 45
            response = env.admin.get("/api/admin/research/queue?limit=1")
            assert response.status_code == 200 and "PRIVATE_" not in response.text
            page = response.json()
            assert page["total"] == 2 and page["limit"] == 1 and page["offset"] == 0
            running = page["jobs"][0]
            assert running["id"] == first["id"] and running["status"] == "running"
            assert running["githubLogin"] == "acceptance-alice"
            assert running["waitSeconds"] == 0 and running["runningSeconds"] == 165
            queued = env.admin.get("/api/admin/research/queue?limit=1&offset=1").json()["jobs"][0]
            assert queued["id"] == second["id"] and queued["status"] == "queued"
            assert queued["githubLogin"] == "acceptance-bob"
            assert queued["waitSeconds"] == 45 and queued["runningSeconds"] is None
            assert not {"name", "query", "report", "model", "title"} & running.keys()
        finally:
            env.generation.release.set()


def test_historical_usage_keeps_acceptance_day_refunds_and_limit_updates(tmp_path):
    with acceptance(tmp_path) as env:
        zone = ZoneInfo("Asia/Shanghai")
        old_day = datetime.fromtimestamp(env.clock[0], zone).date()
        boundary = datetime.combine(old_day + timedelta(days=1), time(), zone).timestamp()
        env.clock[0] = boundary - 10
        first_study, second_study = study(env.alice), study(env.bob)
        env.generation.release.clear()
        try:
            first = job(env.alice, first_study["id"], "HOLD_PRIVATE_CROSS_MIDNIGHT")
            assert env.generation.started.wait(2)
            failure = job(env.bob, second_study["id"], "FAIL_ONCE_PRIVATE_HISTORY")
            refunded = job(env.alice, first_study["id"], "PRIVATE_REFUND_BEFORE_START")
            # A controlled infrastructure failure before start uses the original store refund path.
            env.app.state.research_store.fail(refunded["id"], code="generation_failed")
            env.clock[0] = boundary + 15
            env.generation.release.set()
            completed = wait_job(env.alice, first_study["id"], first["id"])
            wait_job(env.bob, second_study["id"], failure["id"], "failed")
            historical = env.admin.get(
                "/api/admin/research/usage", params={"day": str(old_day)}
            ).json()
            assert historical["day"] == str(old_day) and len(historical["usage"]) == 2
            rows = {item["userId"]: item for item in historical["usage"]}
            alice = rows[env.alice_member["user_id"]]
            bob = rows[env.bob_member["user_id"]]
            assert alice["githubLogin"] == "acceptance-alice"
            assert alice["day"] == str(old_day)
            assert [
                alice[key] for key in ("accepted", "charged", "refunded", "succeeded", "failed")
            ] == [2, 1, 1, 1, 1]
            assert [
                bob[key] for key in ("accepted", "charged", "refunded", "succeeded", "failed")
            ] == [1, 1, 0, 0, 1]
            assert env.admin.get("/api/admin/research/usage").json()["usage"] == []
            env.generation.started.clear()
            env.generation.release.clear()
            current = job(env.alice, first_study["id"], "HOLD_PRIVATE_TODAY")
            assert env.generation.started.wait(2)
            before = env.admin.get("/api/admin/research/usage").json()
            assert before["day"] == str(old_day + timedelta(days=1))
            assert before["usage"][0]["charged"] == before["usage"][0]["active"] == 1
            old_again = env.admin.get(
                "/api/admin/research/usage", params={"day": str(old_day)}
            ).json()
            assert (
                next(
                    item
                    for item in old_again["usage"]
                    if item["userId"] == env.alice_member["user_id"]
                )["active"]
                == 1
            )
            env.policy(env.alice_member, daily_generation_limit=8, active_job_limit=2)
            assert env.admin.get("/api/admin/research/usage").json()["usage"][0]["charged"] == 1
            env.policy(env.alice_member, daily_generation_limit=0)
            rejected = env.alice.post(
                f"{STUDIES}/{first_study['id']}/jobs",
                json={"query": "PRIVATE_LIMIT_ZERO", "days": 30},
                headers=headers(env.alice, "controlled-zero"),
            )
            assert rejected.status_code == 429
            assert env.alice.get(completed["report"]["html"]).status_code == 200
            assert (
                env.alice.get(f"{STUDIES}/{first_study['id']}/jobs/{current['id']}").json()[
                    "status"
                ]
                == "running"
            )
            for invalid in ("2026-02-30", "2026-1-01", "not-a-date"):
                assert (
                    env.admin.get("/api/admin/research/usage", params={"day": invalid}).status_code
                    == 422
                )
        finally:
            env.generation.release.set()


def test_admin_metadata_keeps_live_permissions_and_private_routes_closed(tmp_path):
    with acceptance(tmp_path) as env:
        anonymous = env.client()
        urls = ("/api/admin/research/queue", "/api/admin/research/usage", "/api/admin/audit")
        for url in urls:
            for client, status in (
                (anonymous, 401),
                (env.alice, 403),
                (env.bob, 403),
                (env.admin, 200),
            ):
                response = client.get(url)
                assert response.status_code == status
                assert response.headers["cache-control"] == "no-store"
        admin_id = env.admin.get("/api/session").json()["member"]["user_id"]
        with sqlite3.connect(env.config.database) as conn:
            conn.execute("UPDATE wb_auth_members SET is_admin=0 WHERE user_id=?", (admin_id,))
        for url in urls:
            assert env.admin.get(url).status_code == 403
        anonymous.close()


def test_display_mapping_is_not_limited_to_the_first_member_page(tmp_path):
    with acceptance(tmp_path) as env:
        with sqlite3.connect(env.config.database) as conn:
            conn.executemany(
                """INSERT INTO wb_auth_members
                   (user_id,github_id,github_login,is_admin,status,daily_generation_limit,active_job_limit,created_at)
                   VALUES (?,?,?,0,'active',5,1,?)""",
                [
                    (
                        f"controlled-many-{index}",
                        10000 + index,
                        f"controlled-name-{index}",
                        env.clock[0],
                    )
                    for index in range(405)
                ],
            )
        payload = {
            "day": "2026-11-28",
            "usage": [
                {"userId": f"controlled-many-{index}", "charged": index} for index in range(405)
            ]
            + [{"userId": "controlled-missing", "charged": 0}],
        }
        result = with_member_logins(env.config.database, payload, "usage")
        assert result["day"] == payload["day"] and "githubLogin" not in payload["usage"][0]
        assert result["usage"][404] == {
            "userId": "controlled-many-404",
            "charged": 404,
            "githubLogin": "controlled-name-404",
        }
        assert result["usage"][-1]["githubLogin"] is None
