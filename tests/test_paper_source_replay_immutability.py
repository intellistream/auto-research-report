"""Filesystem effects of the formal replay boundary; synthetic parser modules only."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("bytecode_disabled", [False, True])
def test_source_replay_preserves_release_files_and_callers_bytecode_setting(
    tmp_path, fail, bytecode_disabled
):
    source = tmp_path / "generator/src"
    modules = {
        "sage_vllm_daily/__init__.py": "",
        "sage_vllm_daily/operators/__init__.py": "",
        "sage_vllm_daily/operators/search/__init__.py": "",
        "sage_vllm_daily/operators/search/_paper_screen_sources.py": (
            "def make_source_snapshot_replay(**kwargs):\n"
            " def replay(snapshot, candidate, documents):\n"
            "  if snapshot['fail']: raise ValueError('synthetic parser failure')\n"
            "  return {'replayed': True}\n"
            " return replay\n"
        ),
        "sage_vllm_daily/orchestration/__init__.py": "",
        "sage_vllm_daily/orchestration/source_review.py": (
            "def _fulltext_title(value): return value\n"
            "def read_source_supplement(*args): return None\n"
        ),
    }
    for name, body in modules.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    before = {
        p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    code = (
        "import json,runpy,sys;"
        "from pathlib import Path;"
        "sys.dont_write_bytecode=json.loads(sys.argv[3]);"
        "api=runpy.run_path(sys.argv[1]);"
        "replay=api['paper_selection_source_replay'](Path(sys.argv[2]));"
        "\ntry:\n"
        " result=replay({'fail':json.loads(sys.argv[4])},{},[])\n"
        "except ValueError as error:\n"
        " result={'error':str(error)}\n"
        "print(json.dumps({'result':result,'bytecode_disabled':sys.dont_write_bytecode}))\n"
    )
    # Deliberately omit -B: read-only replay must also be safe when embedded by
    # an isolated caller whose Python environment variables are ignored by -I.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            str(ROOT / "deploy/daily-report/coverage_gate.py"),
            str(source),
            json.dumps(bytecode_disabled),
            json.dumps(fail),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "result": {"error": "synthetic parser failure"} if fail else {"replayed": True},
        "bytecode_disabled": bytecode_disabled,
    }
    after = {
        p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    assert after == before
