"""Configuration validation does not echo secrets or permit inherited runtime settings."""

import importlib.util
import json
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "scripts/run_workbench_server.py"
spec = importlib.util.spec_from_file_location("workbench_runner", MODULE)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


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
