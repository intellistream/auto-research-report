"""Consistent WAL archives are private, explicit, inert by default and unassigned."""

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from sage_vllm_daily.workbench.operations import consistent_backup, inventory

SHA = "0fdf0d94b6e70a2d672dd883ca0b0ee8c83a5936"


def legacy_database(path):
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE service_metadata (key TEXT, value TEXT)")
    connection.execute("INSERT INTO service_metadata VALUES ('audience', 'public')")
    connection.execute("CREATE TABLE jobs (id TEXT, report TEXT)")
    connection.execute("INSERT INTO jobs VALUES ('unassigned', 'LEGACY_PRIVATE_BODY')")
    connection.commit()
    return connection


@pytest.mark.skipif(
    os.name != "posix", reason="Private runtime verifies POSIX modes under Linux/WSL"
)
def test_archive_dry_run_and_consistent_wal_backup(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    source = live / "research.sqlite3"
    with legacy_database(source) as connection:
        output = tmp_path / "archives"
        plan = consistent_backup(source, output, role="legacy-anonymous", source_commit=SHA)
        assert plan["dryRun"] and not output.exists()
        connection.execute("INSERT INTO jobs VALUES ('wal-only', 'SECOND_BODY')")
        connection.commit()
        result = consistent_backup(
            source, output, role="legacy-anonymous", source_commit=SHA, execute=True
        )
        backup = Path(result["database"])
        receipt = json.loads(Path(result["receipt"]).read_text())
        assert receipt["sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert stat.S_IMODE(output.stat().st_mode) == 0o700
        with sqlite3.connect(backup) as restored:
            assert restored.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
            assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not result["sourceChanged"] and not result["oldEntrypointsClosed"]
        assert "LEGACY_PRIVATE_BODY" not in json.dumps(result)
        assert "owner" not in receipt
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2


@pytest.mark.skipif(
    os.name != "posix", reason="Private runtime verifies POSIX modes under Linux/WSL"
)
def test_archive_refuses_ambiguous_paths_roles_and_overwrite(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    source = live / "research.sqlite3"
    with legacy_database(source) as connection:
        with pytest.raises(ValueError):
            consistent_backup(source, live / "nested", role="legacy-anonymous", source_commit=SHA)
        link = tmp_path / "linked.sqlite3"
        link.symlink_to(source)
        with pytest.raises(ValueError):
            consistent_backup(
                link, tmp_path / "archive", role="legacy-anonymous", source_commit=SHA
            )
        with pytest.raises(ValueError):
            consistent_backup(source, tmp_path / "archive", role="workbench", source_commit=SHA)
        connection.execute("UPDATE service_metadata SET value='internal'")
        connection.commit()
        with pytest.raises(ValueError):
            consistent_backup(
                source, tmp_path / "archive", role="legacy-anonymous", source_commit=SHA
            )


def test_inventory_lists_every_anonymous_entry_without_touching_services(tmp_path):
    manifest = tmp_path / "entries.json"
    entry = dict(
        name="test",
        baseUrl="http://127.0.0.1:18766",
        service="REVIEW",
        tunnel="REVIEW",
        publisher="REVIEW",
        directPort="REVIEW",
        dataDirectory="REVIEW",
    )
    manifest.write_text(json.dumps([entry]))
    result = inventory(manifest)
    assert result["dryRun"] and not result["entries"][0]["verifiedClosed"]
    paths = result["entries"][0]["paths"]
    assert {"method": "POST", "path": "/api/research/jobs"} in paths
    assert any(row["path"].endswith("/report.pdf?download=1") for row in paths)
    entry["baseUrl"] = "https://user:secret@example.org"
    manifest.write_text(json.dumps([entry]))
    with pytest.raises(ValueError):
        inventory(manifest)
