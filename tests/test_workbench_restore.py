"""Restore an old real workbench backup without resurrecting data or access."""

import hashlib
import sqlite3
from pathlib import Path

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

from sage_vllm_daily.workbench.app import _prepare_directory, create_app
from sage_vllm_daily.workbench.config import WorkbenchConfig
from sage_vllm_daily.workbench.operations import consistent_backup
from sage_vllm_daily.workbench.restore import stage_restore

SHA = "0fdf0d94b6e70a2d672dd883ca0b0ee8c83a5936"


def test_staged_restore_replays_latest_deletion_expiry_membership_usage_and_revokes_every_session(
    tmp_path,
):
    with acceptance(tmp_path / "original") as env:
        a, m = env.alice, env.admin
        owned = study(a)
        deleted = wait_job(a, owned["id"], job(a, owned["id"], "PRIVATE_TO_DELETE")["id"])
        expired = wait_job(a, owned["id"], job(a, owned["id"], "PRIVATE_TO_EXPIRE")["id"])
        old_cookies = list(a.cookies.jar)
        # Pending OAuth and membership-confirmation state must not survive either.
        outsider = env.client()
        assert outsider.get("/auth/github/login").status_code == 302
        assert (
            m.post(
                "/api/admin/members/resolve", json={"github_login": "outsider"}, headers=headers(m)
            ).status_code
            == 200
        )
        backup = consistent_backup(
            env.config.database,
            tmp_path / "backups",
            role="workbench",
            source_commit=SHA,
            execute=True,
        )
        assert (
            a.delete(
                f"{STUDIES}/{owned['id']}/jobs/{deleted['id']}", headers=headers(a)
            ).status_code
            == 204
        )
        env.clock[0] += 91 * 86400
        env.app.state.research_store.prune()
        assert login(m, env.provider, "admin").status_code == 200
        env.policy(env.alice_member, status="disabled", daily_generation_limit=0)
        config, auth, provider, generator, clock = (
            env.config,
            env.auth_config,
            env.provider,
            env.generation,
            env.clock,
        )
    journal = config.revocation_dir / "research-deletions.jsonl"
    target = tmp_path / "restored"
    before = hashlib.sha256(config.database.read_bytes()).hexdigest()
    plan = stage_restore(backup["receipt"], config.database, journal, target)
    assert plan["dryRun"] and not target.exists()
    result = stage_restore(
        backup["receipt"], config.database, journal, target, execute=True, clock=lambda: clock[0]
    )
    assert result["allSessionsRevoked"] and result["readyForReviewedStartup"]
    assert hashlib.sha256(config.database.read_bytes()).hexdigest() == before
    assert not (target / "restore-pending.json").exists()
    with sqlite3.connect(target / "workbench.sqlite3") as connection:
        for table in (
            "wb_auth_sessions",
            "wb_auth_oauth",
            "wb_auth_invitations",
            "wb_auth_notices",
        ):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        member = connection.execute(
            "SELECT status,daily_generation_limit FROM wb_auth_members WHERE user_id=?",
            (env.alice_member["user_id"],),
        ).fetchone()
        assert member == ("disabled", 0)
        assert connection.execute("SELECT count(*) FROM wb_research_usage").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT count(*) FROM wb_research_jobs WHERE id=?", (deleted["id"],)
            ).fetchone()[0]
            == 0
        )
        assert connection.execute(
            "SELECT report_json,html,pdf FROM wb_research_jobs WHERE id=?", (expired["id"],)
        ).fetchone() == (None, None, None)
    restored_config = WorkbenchConfig(ORIGIN, target, minimum_free_bytes=0)
    app = create_app(
        config=restored_config,
        auth_config=auth,
        github=provider,
        query=generator,
        pdf_renderer=lambda report, path: path.write_bytes(b"%PDF-controlled"),
        clock=lambda: clock[0],
    )
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as admin:
        assert login(admin, provider, "admin").status_code == 200
        prior = TestClient(app, base_url=ORIGIN, follow_redirects=False)
        for cookie in old_cookies:
            prior.cookies.jar.set_cookie(cookie)
        assert prior.get(STUDIES).status_code in {401, 403}
        assert login(prior, provider, "alice").status_code == 403
        response = admin.patch(
            f"/api/admin/members/{env.alice_member['user_id']}",
            json={"status": "active"},
            headers=headers(admin),
        )
        assert response.status_code == 200
        assert prior.get(STUDIES).status_code in {401, 403}
        assert login(prior, provider, "alice").status_code == 200
        assert prior.get(deleted["report"]["json"]).status_code == 404
        assert prior.get(expired["report"]["json"]).status_code == 410
        assert prior.get(f"{STUDIES}/{owned['id']}").json()["reportCount"] == 0


def test_restore_newer_data_or_bad_journal_stays_offline_and_never_overwrites_live(tmp_path):
    with acceptance(tmp_path / "original") as env:
        owned = study(env.alice)
        wait_job(env.alice, owned["id"], job(env.alice, owned["id"])["id"])
        backup = consistent_backup(
            env.config.database,
            tmp_path / "backups",
            role="workbench",
            source_commit=SHA,
            execute=True,
        )
        study(env.alice, name="PRIVATE_NEWER_STUDY")
        config = env.config
    target = tmp_path / "blocked-restore"
    journal = config.revocation_dir / "research-deletions.jsonl"
    with pytest.raises(ValueError, match="newer research"):
        stage_restore(backup["receipt"], config.database, journal, target, execute=True)
    assert (target / "restore-pending.json").exists()
    with pytest.raises(ValueError, match="restore checks"):
        _prepare_directory(WorkbenchConfig(ORIGIN, target))
    with pytest.raises(ValueError):
        stage_restore(backup["receipt"], config.database, journal, target, execute=True)
    with sqlite3.connect(config.database) as live:
        assert live.execute("SELECT count(*) FROM wb_research_studies").fetchone()[0] == 2


def test_restore_requires_unchanged_checksum_latest_journal_and_stopped_source(tmp_path):
    with acceptance(tmp_path / "original") as env:
        backup = consistent_backup(
            env.config.database,
            tmp_path / "backups",
            role="workbench",
            source_commit=SHA,
            execute=True,
        )
        journal = env.config.revocation_dir / "research-deletions.jsonl"
        with pytest.raises(RuntimeError, match="already in use"):
            stage_restore(
                backup["receipt"],
                env.config.database,
                journal,
                tmp_path / "while-live",
                execute=True,
            )
        with pytest.raises(ValueError):
            stage_restore(
                backup["receipt"],
                env.config.database,
                tmp_path / "missing",
                tmp_path / "no-journal",
            )
        artifact = Path(backup["database"])
        artifact.write_bytes(artifact.read_bytes() + b"tamper")
        with pytest.raises(ValueError, match="checksum"):
            stage_restore(backup["receipt"], env.config.database, journal, tmp_path / "tamper")


def test_restore_rejects_stale_journal_and_equal_timestamp_newer_edit(tmp_path):
    with acceptance(tmp_path / "original") as env:
        owned = study(env.alice)
        result = wait_job(env.alice, owned["id"], job(env.alice, owned["id"])["id"])
        backup = consistent_backup(
            env.config.database,
            tmp_path / "backups",
            role="workbench",
            source_commit=SHA,
            execute=True,
        )
        assert (
            env.alice.delete(
                f"{STUDIES}/{owned['id']}/jobs/{result['id']}", headers=headers(env.alice)
            ).status_code
            == 204
        )
        config = env.config
    stale = tmp_path / "stale.jsonl"
    stale.write_text("")
    stale.chmod(0o600)
    with pytest.raises(ValueError, match="stale"):
        stage_restore(backup["receipt"], config.database, stale, tmp_path / "stale-target")
    # An equal timestamp does not make a changed research name safe to roll back.
    with sqlite3.connect(config.database) as connection:
        connection.execute("UPDATE wb_research_studies SET name='PRIVATE_RENAMED'")
    with pytest.raises(ValueError, match="newer research"):
        stage_restore(
            backup["receipt"],
            config.database,
            config.revocation_dir / "research-deletions.jsonl",
            tmp_path / "changed-target",
            execute=True,
        )
