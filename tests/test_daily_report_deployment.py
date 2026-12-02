"""Local Git/temporary-directory deployment contracts; no remote service or model."""

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


deployment = module("formal_daily_deployment", ROOT / "scripts/deploy_daily_report.py")
scheduler = module("formal_daily_scheduler", ROOT / "deploy/daily-report/scheduler.py")


@pytest.fixture
def committed_runtime(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in {
        "src/sage_vllm_daily/__init__.py": "# committed package\n",
        "config/example.json": "{}\n",
        "scripts/tool.py": "# tool\n",
        "pyproject.toml": "[project]\nname='fixture'\nversion='1.0'\n",
        "README.md": "fixture runtime\n",
    }.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    controls = repo / "deploy/daily-report"
    controls.mkdir(parents=True)
    for name in (*deployment.CONTROL_FILES, "entrypoint.py"):
        (controls / name).write_bytes((ROOT / "deploy/daily-report" / name).read_bytes())
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=CPU fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "runtime",
        ],
    ):
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
            check=True,
            capture_output=True,
        )
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    target = tmp_path / "target"
    target.mkdir()
    return repo, commit, target


def test_exact_commit_archive_ignores_dirty_checkout_and_never_overwrites_receipt(
    committed_runtime,
):
    repo, commit, target = committed_runtime
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "true"], check=True)
    (repo / "README.md").write_text("uncommitted change", encoding="utf-8")
    release, receipt = deployment.stage_release(repo, commit, target)
    assert (release / "generator/README.md").read_text() == "fixture runtime\n"
    assert receipt["source_commit"] == commit
    assert (release / "entrypoint.py").read_bytes() == (
        release / "generator/deploy/daily-report/entrypoint.py"
    ).read_bytes()
    before = (release / "release-receipt.json").read_bytes()
    assert deployment.stage_release(repo, commit, target)[0] == release
    assert (release / "release-receipt.json").read_bytes() == before
    (release / "generator/README.md").write_text("tamper", encoding="utf-8")
    with pytest.raises(ValueError, match="changed bytes"):
        deployment.stage_release(repo, commit, target)
    assert not (target / "config").exists()


@pytest.mark.parametrize("commit", ["main", "a" * 39, "A" * 40, "a" * 41])
def test_branch_or_abbreviated_commit_rejected(tmp_path, commit):
    with pytest.raises(ValueError, match="40-hex"):
        deployment.git_archive(tmp_path, commit)


def test_git_archive_export_substitution_is_not_mistaken_for_committed_bytes(committed_runtime):
    repo, _, target = committed_runtime
    (repo / "README.md").write_text("$Format:%H$\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("README.md export-subst\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "substitution",
        ],
        check=True,
        capture_output=True,
    )
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    with pytest.raises(ValueError, match="committed Git blob"):
        deployment.stage_release(repo, commit, target)
    assert not (target / "releases" / ("git-" + commit)).exists()


def test_existing_receipt_metadata_cannot_be_silently_changed(committed_runtime):
    repo, commit, target = committed_runtime
    release, receipt = deployment.stage_release(repo, commit, target)
    receipt["daily_kimi_limit"] = 99
    (release / "release-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="no old receipt"):
        deployment.stage_release(repo, commit, target)


def test_service_user_probes_require_success_and_actual_import_path(committed_runtime):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    calls = []

    def successful(command, **kwargs):
        calls.append(command)
        assert command[:4] == ["runuser", "-u", "dailyreport", "--"]
        assert "-I" in command and "-B" in command
        assert kwargs["cwd"] == release
        if "--release-info" in command:
            text = json.dumps(
                {"base_commit": commit, "release_id": release.name, **deployment.RELEASE_METADATA}
            )
        elif "--help" in command:
            text = "usage: assemble-report"
        else:
            text = json.dumps(
                {
                    "source_root": str((release / "generator/src").resolve()),
                    "module_files": {
                        "package": str(release / "generator/src/sage_vllm_daily/__init__.py")
                    },
                }
            )
        return subprocess.CompletedProcess(command, 0, text, "")

    assert (
        len(
            deployment.probe_release(
                release, Path("/venv/bin/python"), "dailyreport", runner=successful
            )
        )
        == 3
    )
    assert len(calls) == 3
    with pytest.raises(ValueError, match="probe failed"):
        deployment.probe_release(
            release,
            Path("/venv/bin/python"),
            "dailyreport",
            runner=lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "denied"),
        )

    def wrong_import(command, **kwargs):
        result = successful(command, **kwargs)
        if "-c" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    {
                        "source_root": str((release / "generator/src").resolve()),
                        "module_files": {"package": str(target / "external.py")},
                    }
                ),
                "",
            )
        return result

    with pytest.raises(ValueError, match="import provenance"):
        deployment.probe_release(
            release, Path("/venv/bin/python"), "dailyreport", runner=wrong_import
        )


def config_for(target, release, commit):
    return {
        "schema_version": 1,
        "timezone": "Asia/Shanghai",
        "data_dir": str(target / "data"),
        "source_dir": str(release / "generator"),
        "font_file": str(target / "font.ttf"),
        "env_file": str(target / "secrets.json"),
        "generator_commit": commit,
        "generator_command": ["/venv/bin/python", "-I", "-B", str(release / "entrypoint.py")],
        "start_date": "2026-11-23",
        "arxiv_inference": True,
    }


def test_new_commit_needs_receipt_bytes_layout_and_preserves_old_state(committed_runtime):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    cfg = config_for(target, release, commit)
    path = target / "scheduler.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    loaded = scheduler.Config.load(path)
    assert loaded.generator_commit == commit
    obj = scheduler.Scheduler(loaded)
    historic = {
        "schema_version": 1,
        "generator_commit": scheduler.FROZEN_COMMIT,
        "days": {"2026-11-25": {"status": "failed", "old_attempt": "keep"}},
    }
    obj.state_path.write_text(json.dumps(historic), encoding="utf-8")
    original = obj.state_path.read_bytes()
    assert obj.load() == historic
    assert obj.state_path.read_bytes() == original
    cfg["generator_commit"] = "b" * 40 if commit != "b" * 40 else "c" * 40
    path.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        scheduler.Config.load(path)
    cfg["generator_commit"] = commit
    path.write_text(json.dumps(cfg), encoding="utf-8")
    (release / "generator/README.md").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        scheduler.Config.load(path)


@pytest.mark.parametrize("legacy", [scheduler.FROZEN_COMMIT, scheduler.ARXIV_GENERATOR_COMMIT])
def test_legacy_config_still_reads_without_migration(tmp_path, legacy):
    cfg = config_for(tmp_path, tmp_path / "historic", legacy)
    cfg["arxiv_inference"] = legacy == scheduler.ARXIV_GENERATOR_COMMIT
    p = tmp_path / "old.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    assert scheduler.Config.load(p).generator_commit == legacy


@pytest.mark.parametrize("attack", ["extra", "nested_receipt", "wrong_entrypoint"])
def test_commit_config_rejects_unbound_runtime_or_command(committed_runtime, attack):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    cfg = config_for(target, release, commit)
    if attack == "extra":
        (release / "generator/src/untracked.py").write_text("# unbound", encoding="utf-8")
    elif attack == "nested_receipt":
        (release / "generator/src/release-receipt.json").write_text("{}", encoding="utf-8")
    else:
        cfg["generator_command"][-1] = str(target / "some_other_entry.py")
    path = target / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ValueError):
        scheduler.Config.load(path)


@pytest.mark.skipif(os.name != "posix", reason="Linux ownership/activation contract")
def test_activation_guard_backup_and_no_data_writes(committed_runtime, monkeypatch):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    (target / "config").mkdir()
    (target / "deploy").mkdir()
    (target / "data").mkdir()
    cfg = config_for(target, target / "old-release", scheduler.ARXIV_GENERATOR_COMMIT)
    p = target / "config/scheduler.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    p.chmod(0o640)
    for name in deployment.CONTROL_FILES:
        (target / "deploy" / name).write_text("old " + name, encoding="utf-8")
    for name in ("state.lock", "generator.lock", "state.json", "model-state.json"):
        (target / "data" / name).write_bytes(b"preserve")
    data_before = {x.name: x.read_bytes() for x in (target / "data").iterdir()}
    original = p.read_bytes()
    probes = [{"kind": k, "passed": True} for k in ("release_info", "help", "source_provenance")]
    with pytest.raises(ValueError, match="SHA guard"):
        deployment.activate_release(target, release, commit, "0" * 64, Path("/venv/python"), probes)
    assert not (target / "deploy/backups").exists()

    @contextmanager
    def read_only_mock_lock(path):
        assert path.read_bytes() == b"preserve"
        yield

    monkeypatch.setattr(deployment, "existing_lock", read_only_mock_lock)
    result = deployment.activate_release(
        target, release, commit, hashlib.sha256(original).hexdigest(), Path("/venv/python"), probes
    )
    new = json.loads(p.read_bytes())
    assert new["generator_commit"] == commit
    assert {k for k in cfg if cfg[k] != new[k]} == {
        "generator_command",
        "source_dir",
        "generator_commit",
    }
    assert stat.S_IMODE(p.stat().st_mode) == 0o640
    assert (Path(result["backup"]) / "scheduler-config.json").read_bytes() == original
    assert {x.name: x.read_bytes() for x in (target / "data").iterdir()} == data_before
    assert result["services_started"] is False


@pytest.mark.skipif(os.name != "posix", reason="Linux atomic activation/locks")
def test_partial_activation_rolls_back_and_busy_existing_lock_is_not_rewritten(
    committed_runtime, monkeypatch
):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    for directory in ("config", "deploy", "data"):
        (target / directory).mkdir()
    cfg = config_for(target, target / "old-release", scheduler.ARXIV_GENERATOR_COMMIT)
    p = target / "config/scheduler.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    for name in deployment.CONTROL_FILES:
        (target / "deploy" / name).write_text("old " + name, encoding="utf-8")
    for name in ("state.lock", "generator.lock"):
        (target / "data" / name).write_bytes(b"unchanged lock")
    before = {
        x: x.read_bytes() for x in [p, *(target / "deploy" / n for n in deployment.CONTROL_FILES)]
    }
    probes = [{"kind": k, "passed": True} for k in ("release_info", "help", "source_provenance")]
    with deployment.existing_lock(target / "data/state.lock"):
        with pytest.raises(ValueError, match="busy"):
            deployment.activate_release(
                target,
                release,
                commit,
                deployment.sha(p.read_bytes()),
                Path("/venv/python"),
                probes,
            )
    assert not (target / "deploy/backups").exists()
    original_atomic = deployment.atomic_preserving
    calls = 0

    def fail_one_switch(path, body, metadata):
        nonlocal calls
        if path.parent == target / "deploy":
            calls += 1
            if calls == 2:
                raise OSError("mocked replacement failure")
        return original_atomic(path, body, metadata)

    monkeypatch.setattr(deployment, "atomic_preserving", fail_one_switch)
    with pytest.raises(OSError, match="mocked replacement failure"):
        deployment.activate_release(
            target, release, commit, deployment.sha(p.read_bytes()), Path("/venv/python"), probes
        )
    assert {x: x.read_bytes() for x in before} == before
    assert (target / "data/state.lock").read_bytes() == b"unchanged lock"


@pytest.mark.skipif(os.name != "posix", reason="Linux exclusive control creation and rollback")
@pytest.mark.parametrize("failure", [None, "config_replace", "external_change"])
def test_new_control_is_created_exclusively_and_only_our_unchanged_file_is_removed(
    committed_runtime, monkeypatch, failure
):
    repo, commit, target = committed_runtime
    release, _ = deployment.stage_release(repo, commit, target)
    for directory in ("config", "deploy", "data"):
        (target / directory).mkdir()
    cfg = config_for(target, target / "old-release", scheduler.ARXIV_GENERATOR_COMMIT)
    config_path = target / "config/scheduler.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    new_control = target / "deploy/prepare_reader_checkpoint.py"
    for name in deployment.CONTROL_FILES:
        if name != new_control.name:
            (target / "deploy" / name).write_text("old " + name, encoding="utf-8")
    for name in ("state.lock", "generator.lock"):
        (target / "data" / name).write_bytes(b"original lock")
    originals = {p: p.read_bytes() for p in (target / "deploy").iterdir()}
    config_before = config_path.read_bytes()
    probes = [{"kind": k, "passed": True} for k in ("release_info", "help", "source_provenance")]
    original_atomic = deployment.atomic_preserving

    def fail_configuration(path, body, metadata, **kwargs):
        if path == config_path and failure is not None:
            if failure == "external_change":
                new_control.write_text("another operator's bytes", encoding="utf-8")
            raise OSError("mocked config switch failure")
        return original_atomic(path, body, metadata, **kwargs)

    monkeypatch.setattr(deployment, "atomic_preserving", fail_configuration)
    if failure:
        error = ValueError if failure == "external_change" else OSError
        with pytest.raises(error):
            deployment.activate_release(
                target, release, commit, deployment.sha(config_before), Path("/venv/python"), probes
            )
        assert config_path.read_bytes() == config_before
        assert {p: p.read_bytes() for p in originals} == originals
        if failure == "external_change":
            assert new_control.read_text() == "another operator's bytes"
        else:
            assert not new_control.exists()
    else:
        result = deployment.activate_release(
            target, release, commit, deployment.sha(config_before), Path("/venv/python"), probes
        )
        assert result["originals"][str(new_control)]["existed"] is False
        assert result["originals"][str(new_control)]["sha256"] is None
        assert (
            new_control.read_bytes()
            == (release / "generator/deploy/daily-report" / new_control.name).read_bytes()
        )
        assert new_control.stat().st_uid == (target / "deploy/scheduler.py").stat().st_uid
        assert stat.S_IMODE(new_control.stat().st_mode) == 0o644
