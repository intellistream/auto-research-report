"""Configuration validation does not echo secrets or permit inherited runtime settings."""

import importlib.util
import json
import os
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "scripts/run_workbench_server.py"
spec = importlib.util.spec_from_file_location("workbench_runner", MODULE)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


@pytest.mark.skipif(
    os.name != "posix", reason="POSIX configuration-file permissions; Linux/WSL deployment"
)
def test_runner_requires_private_explicit_config_and_model(tmp_path):
    path = tmp_path / "service.json"
    config = {
        "WORKBENCH_WEB_DIR": str(tmp_path / "web"),
        "OPENCODE_GO_API_KEY": "CONTROLLED_NOT_A_REAL_CREDENTIAL",
    }
    path.write_text(json.dumps(config))
    path.chmod(0o644)
    with pytest.raises(ValueError):
        runner.load_configuration(path)
    path.chmod(0o600)
    assert runner.load_configuration(path)["RESEARCH_MODEL_BACKEND"] == "opencode-go"
    config["RESEARCH_API_PROXY"] = "https://anonymous.invalid"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        runner.load_configuration(path)
    path.unlink()
    path.symlink_to(MODULE)
    with pytest.raises(ValueError):
        runner.load_configuration(path)


def test_check_mode_validates_complete_config_without_opening_database_or_echoing_secrets(tmp_path):
    import hashlib
    import subprocess
    import sys

    pytest.importorskip("sage_vllm_daily.workbench.auth.service", reason="Requires T01 PR #84")
    web = tmp_path / "web"
    web.mkdir()
    content = b"<html>controlled artifact</html>"
    (web / "index.html").write_bytes(content)
    (web / "workbench-release.json").write_text(
        json.dumps(
            {
                "format": "research-workbench-web-v1",
                "mode": "workbench",
                "api": "same-origin",
                "base": "/",
                "sourceCommit": "a" * 40,
                "files": {"index.html": hashlib.sha256(content).hexdigest()},
            }
        )
    )
    data = tmp_path / "never-created-data"
    path = tmp_path / "private-config.json"
    settings = {
        "WORKBENCH_ORIGIN": "https://workbench.example.test",
        "WORKBENCH_DATA_DIR": str(data),
        "WORKBENCH_WEB_DIR": str(web),
        "WORKBENCH_GITHUB_CLIENT_ID": "controlled",
        "WORKBENCH_GITHUB_CLIENT_SECRET": "PRIVATE_NOT_REAL_OAUTH_SECRET",
        "WORKBENCH_BOOTSTRAP_GITHUB_ID": "1101",
        "OPENCODE_GO_API_KEY": "PRIVATE_NOT_REAL_MODEL_SECRET",
    }
    path.write_text(json.dumps(settings))
    path.chmod(0o600)
    result = subprocess.run(
        [sys.executable, str(MODULE), "--config", str(path), "--check"],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert not data.exists()
    assert "PRIVATE_" not in result.stdout + result.stderr
    settings["UNSUPPORTED_PRIVATE_TOKEN"] = "PRIVATE_MUST_NOT_BE_ECHOED"
    path.write_text(json.dumps(settings))
    rejected = subprocess.run(
        [sys.executable, str(MODULE), "--config", str(path), "--check"],
        text=True,
        capture_output=True,
    )
    assert rejected.returncode == 2
    assert "PRIVATE_" not in rejected.stdout + rejected.stderr
    assert not data.exists()
