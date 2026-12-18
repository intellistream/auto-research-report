"""Installed-package and OS-boundary regressions for the opt-in SAGE lane."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path

import pytest
from packaging.requirements import Requirement


def test_installed_core_is_declared_and_comes_from_this_checkout():
    import research_agent_core.contracts as contracts

    root = Path(__file__).resolve().parents[1]
    assert (
        Path(contracts.__file__).resolve().is_relative_to(root / "packages/research-agent-core/src")
    )
    requirement = next(
        Requirement(value)
        for value in importlib.metadata.requires("auto-research-report")
        if Requirement(value).name == "research-agent-core"
    )
    assert str(requirement.specifier) == "==1.0.0"
    assert requirement.marker is not None
    assert requirement.marker.evaluate({"extra": "repair"})
    assert not requirement.marker.evaluate({"extra": ""})


def test_daily_report_off_import_needs_neither_sage_nor_core(tmp_path):
    script = """
import importlib.abc
import inspect
import sys

class DenyOptional(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'sage', 'research_agent_core'}:
            raise ModuleNotFoundError('optional execution dependency is unavailable')

sys.meta_path.insert(0, DenyOptional())
from sage_vllm_daily.orchestration.daily_report import run_daily_report
assert inspect.signature(run_daily_report).parameters['repair_mode'].default == 'off'
assert not any(name == 'sage' or name.startswith('sage.') for name in sys.modules)
assert not any(name.startswith('research_agent_core') for name in sys.modules)
print('off_import_ok')
"""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "off_import_ok"


def test_execution_module_imports_do_not_require_posix_modules(tmp_path):
    script = """
import importlib.abc
import sys

class DenyPosix(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'fcntl', 'resource'}:
            raise ModuleNotFoundError('POSIX-only module is unavailable')

sys.meta_path.insert(0, DenyPosix())
import sage_vllm_daily.runtime.stage_runner
import sage_vllm_daily.editorial.repair_tools
assert 'resource' not in sys.modules and 'fcntl' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_workspace_file_lock_blocks_an_independent_process(tmp_path):
    from test_repair_tools import workspace

    ws = workspace(tmp_path)
    script = """
import os
import sys
from pathlib import Path
from sage_vllm_daily.editorial.repair_tools import _file_lock, _open_regular
fd = _open_regular(Path(sys.argv[1]), os.O_RDWR)
try:
    _file_lock(fd, acquire=True)
    print('locked', flush=True)
    sys.stdin.readline()
finally:
    _file_lock(fd, acquire=False)
    os.close(fd)
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(ws.root / ".lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            # A bounded reader future also bounds a broken child's startup.
            assert pool.submit(process.stdout.readline).result(timeout=15).strip() == "locked"
            waiting = pool.submit(ws.entry_hash, "a")
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.1)
            process.stdin.write("release\n")
            process.stdin.flush()
            assert waiting.result(timeout=15) == ws.repair_entry("a").original_hash
            assert process.wait(timeout=15) == 0, process.stderr.read()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)
            pool.shutdown(wait=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction/reparse-point boundary")
def test_windows_directory_junction_is_rejected_without_symlink_privilege(tmp_path):
    from test_repair_tools import workspace

    from sage_vllm_daily.editorial.repair_tools import RepairToolError, _safe

    ws = workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = ws.working / "junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0
    with pytest.raises(RepairToolError, match="path_denied"):
        _safe(ws.working, "junction/evidence.json")
    from sage_vllm_daily.orchestration.daily_report import _archive_file

    with pytest.raises(ValueError, match="archive symlink denied"):
        _archive_file(ws.working, "junction/evidence.json")


def test_archive_host_paths_preserve_portable_relative_names(tmp_path):
    from sage_vllm_daily.orchestration.daily_report import _archive_file

    nested = tmp_path / "materials" / "source.json"
    nested.parent.mkdir()
    nested.write_text(json.dumps({"body": "public evidence"}), encoding="utf-8", newline="\n")
    assert _archive_file(tmp_path, Path("materials") / "source.json") == nested
    for invalid in ("materials\\source.json", "C:/evidence.json", "../evidence.json"):
        with pytest.raises(ValueError, match="archive path denied"):
            _archive_file(tmp_path, invalid)
